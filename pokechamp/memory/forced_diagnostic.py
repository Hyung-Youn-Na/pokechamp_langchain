"""Isolated force-active memory-evolution diagnostic.

This module is intentionally separate from the registered 326-battle
controller.  It creates a disposable snapshot repository, learns only from a
prefix of the frozen TRAIN manifest, and evaluates P0 versus the resulting
snapshot on later (unseen-to-that-lineage) TRAIN pairings.  DEV/HOLDOUT and
registered protocol roots are never opened for writing.
"""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
from dataclasses import dataclass
from pathlib import Path
from statistics import mean
from typing import Any, Mapping, Sequence

from .evaluation import HARD_FAILURE_FIELDS, normalize_runner_result
from .evolution.artifacts import (
    atomic_write_bytes,
    atomic_write_json,
    canonical_json_bytes,
    read_json,
    read_jsonl,
    sha256_bytes,
    sha256_file,
)
from .evolution.models import Assignment, ProtectedSplitLedger
from .evolution.postbattle import EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE
from .evolution.snapshots import Snapshot, SnapshotRepository
from .p0_audit import validate_p0_bundle
from .protocol import (
    JobContext,
    OrchestratedTrainingExecutor,
    ProtocolRuntimeConfig,
    SubprocessProtocolExecutor,
    _implementation_contract_files,
)


DIAGNOSTIC_SCHEMA = "pokechamp-forced-evolution-diagnostic-v1"
DIAGNOSTIC_MODE = "forced_efficacy"
LINEAGE_ID = "diagnostic-force-active"
DIAGNOSTIC_CONTRACT_EXTRAS = (
    "scripts/exp/run_forced_evolution_diagnostic.py",
    "scripts/memory/evolve_lineage.py",
)


def _object(path: Path) -> Mapping[str, Any]:
    value = read_json(path)
    if not isinstance(value, Mapping):
        raise ValueError(f"expected JSON object: {path}")
    return value


def _write_or_verify_json(path: Path, value: Mapping[str, Any]) -> None:
    expected = dict(value)
    if path.exists():
        if read_json(path) != expected:
            raise ValueError(f"immutable diagnostic artifact conflict: {path}")
        return
    atomic_write_json(path, expected, exclusive=True)


def _write_or_verify_bytes(path: Path, raw: bytes) -> None:
    if path.exists():
        if path.read_bytes() != raw:
            raise ValueError(f"immutable diagnostic artifact conflict: {path}")
        return
    atomic_write_bytes(path, raw, exclusive=True)


def _git_commit(project_root: Path) -> str:
    completed = subprocess.run(
        ["git", "-C", str(project_root), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _contract_hash(project_root: Path, relative_paths: Sequence[str]) -> str:
    digest = hashlib.sha256()
    for relative in sorted(relative_paths):
        path = project_root / relative
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"diagnostic contract file missing: {path}")
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _diagnostic_contract_files(project_root: Path) -> tuple[str, ...]:
    return tuple(
        sorted(
            set(_implementation_contract_files(project_root))
            | set(DIAGNOSTIC_CONTRACT_EXTRAS)
        )
    )


def _normalise_hash(value: Any) -> str:
    digest = str(value or "").removeprefix("sha256:").lower()
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError(f"invalid SHA-256 digest: {value!r}")
    return digest


def _pairing_id(player_hash: str, opponent_hash: str) -> str:
    # Frozen v3 manifests and the registered schedule bind pairing identity to
    # their canonical ``sha256:<digest>`` strings, including the prefix.
    player = f"sha256:{_normalise_hash(player_hash)}"
    opponent = f"sha256:{_normalise_hash(opponent_hash)}"
    return "matchup:" + sha256_bytes(f"{player}>{opponent}".encode("utf-8"))


def _evaluation_arm_order(seed_position: int, pairing_index: int) -> tuple[str, str]:
    if (seed_position + pairing_index) % 2 == 0:
        return ("P0", "FORCED")
    return ("FORCED", "P0")


def _validate_train_manifest(value: Mapping[str, Any]) -> int:
    if (
        value.get("schema") != "pokechamp-fixed-team-manifest-v3"
        or value.get("immutable") is not True
        or str(value.get("split", "")).lower() != "train"
        or value.get("battle_format") != "gen9ou"
    ):
        raise ValueError("diagnostic requires the immutable gen9ou TRAIN manifest")
    player = value.get("player")
    opponent = value.get("opponent")
    if not isinstance(player, Mapping) or not isinstance(opponent, Mapping):
        raise ValueError("TRAIN manifest roles are missing")
    player_teams = player.get("teams")
    opponent_teams = opponent.get("teams")
    if (
        not isinstance(player_teams, list)
        or not isinstance(opponent_teams, list)
        or len(player_teams) != len(opponent_teams)
        or not player_teams
    ):
        raise ValueError("TRAIN manifest pairings are malformed")
    for side, teams in (("player", player_teams), ("opponent", opponent_teams)):
        for index, team in enumerate(teams):
            if not isinstance(team, Mapping):
                raise ValueError(f"{side} TRAIN row {index} is not an object")
            _normalise_hash(team.get("packed_sha256"))
            if not isinstance(team.get("pool_index"), int):
                raise ValueError(f"{side} TRAIN row {index} lacks pool_index")
    return len(player_teams)


def _team_row(manifest: Mapping[str, Any], side: str, offset: int) -> Mapping[str, Any]:
    role = manifest.get(side)
    if not isinstance(role, Mapping):
        raise ValueError(f"manifest role is missing: {side}")
    teams = role.get("teams")
    if not isinstance(teams, list) or offset < 0 or offset >= len(teams):
        raise ValueError(f"manifest offset is invalid: {side}[{offset}]")
    row = teams[offset]
    if not isinstance(row, Mapping):
        raise ValueError(f"manifest row is malformed: {side}[{offset}]")
    return row


def _job_record(
    manifest: Mapping[str, Any],
    *,
    job_id: str,
    phase: str,
    arm: str,
    offset: int,
    seed: int,
    experience_index: int,
    snapshot_hash: str,
    writes_store: bool,
) -> dict[str, Any]:
    player = _team_row(manifest, "player", offset)
    opponent = _team_row(manifest, "opponent", offset)
    player_hash = f"sha256:{_normalise_hash(player['packed_sha256'])}"
    opponent_hash = f"sha256:{_normalise_hash(opponent['packed_sha256'])}"
    return {
        "job_id": job_id,
        "phase": phase,
        "stage": "forced_evolution_diagnostic",
        "arm": arm,
        "lineage": 1,
        "lineage_seed": seed,
        "matchup_id": _pairing_id(player_hash, opponent_hash),
        "matchup_index": offset,
        "experience_index": experience_index,
        "memory_mode": "read_only",
        "memory_layers": "both",
        "memory_snapshot": arm,
        "resolved_memory_snapshot_hash": snapshot_hash,
        "expected_memory_snapshot_hash": snapshot_hash,
        "player_packed_sha256": player_hash,
        "opponent_packed_sha256": opponent_hash,
        "player_team_idx": int(player["pool_index"]),
        "opponent_team_idx": int(opponent["pool_index"]),
        "writes_store": writes_store,
    }


def _assert_clean_result(row: Mapping[str, Any]) -> None:
    failures = {field: int(row.get(field, 0)) for field in HARD_FAILURE_FIELDS}
    if row.get("phase") == "diagnostic_train":
        # The force-active diagnostic intentionally records the bounded
        # mechanics catalog as advisory; every other normalized hard failure
        # remains fatal here and evaluation never gets this exception.
        failures["mechanics_validation_failures"] = 0
    nonzero = {field: value for field, value in failures.items() if value != 0}
    if nonzero:
        raise ValueError(f"diagnostic runner hard failures: {nonzero}")
    if row.get("finished") is not True or row.get("outcome") not in {
        "win",
        "loss",
        "tie",
    }:
        raise ValueError("diagnostic battle has no terminal outcome")
    expected_snapshot = _normalise_hash(row.get("expected_memory_snapshot_hash"))
    actual_snapshot = _normalise_hash(row.get("memory_snapshot_hash"))
    if not expected_snapshot or actual_snapshot != expected_snapshot:
        raise ValueError(
            "diagnostic memory snapshot mismatch: "
            f"expected={expected_snapshot or '<missing>'} "
            f"actual={actual_snapshot or '<missing>'}"
        )


def _exact_mcnemar_p(discordant_positive: int, discordant_negative: int) -> float:
    total = discordant_positive + discordant_negative
    if total == 0:
        return 1.0
    tail = min(discordant_positive, discordant_negative)
    probability = sum(math.comb(total, k) for k in range(tail + 1)) / (2**total)
    return min(1.0, 2.0 * probability)


def _artifact_decisions(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    artifacts = row.get("artifacts")
    if not isinstance(artifacts, Mapping):
        return []
    descriptor = artifacts.get("decisions_jsonl")
    if not isinstance(descriptor, Mapping) or descriptor.get("exists") is not True:
        return []
    path = Path(str(descriptor.get("path", "")))
    if not path.is_file() or path.is_symlink():
        raise ValueError("diagnostic decision artifact is missing")
    if descriptor.get("sha256") != sha256_file(path):
        raise ValueError("diagnostic decision artifact digest differs")
    return read_jsonl(path)


def analyze_forced_evaluation(
    rows: Sequence[Mapping[str, Any]], forced_skill_ids: Sequence[str]
) -> dict[str, Any]:
    """Summarize paired P0/forced outcomes without making promotion claims."""

    pairs: dict[tuple[int, str], dict[str, Mapping[str, Any]]] = {}
    for row in rows:
        seed = int(row.get("lineage_seed", 0))
        matchup = str(row.get("matchup_id", ""))
        arm = str(row.get("arm", ""))
        if arm not in {"P0", "FORCED"} or not matchup:
            raise ValueError("diagnostic evaluation row identity is malformed")
        cell = pairs.setdefault((seed, matchup), {})
        if arm in cell:
            raise ValueError("duplicate diagnostic evaluation arm")
        cell[arm] = row
    if not pairs or any(set(cell) != {"P0", "FORCED"} for cell in pairs.values()):
        raise ValueError("diagnostic paired evaluation is incomplete")

    p0_rows = [cell["P0"] for cell in pairs.values()]
    forced_rows = [cell["FORCED"] for cell in pairs.values()]
    positive = sum(
        int(forced.get("won", 0) == 1 and p0.get("won", 0) != 1)
        for p0, forced in zip(p0_rows, forced_rows)
    )
    negative = sum(
        int(p0.get("won", 0) == 1 and forced.get("won", 0) != 1)
        for p0, forced in zip(p0_rows, forced_rows)
    )
    forced_ids = set(forced_skill_ids)
    decision_count = 0
    forced_hit_decisions = 0
    lead_decisions = 0
    lead_hit_decisions = 0
    hit_skill_ids: set[str] = set()
    for row in forced_rows:
        for decision in _artifact_decisions(row):
            decision_count += 1
            retrieved = {
                str(value) for value in decision.get("retrieved_skill_ids", ())
            }
            hits = retrieved & forced_ids
            if hits:
                forced_hit_decisions += 1
                hit_skill_ids.update(hits)
            if decision.get("decision_type") == "lead":
                lead_decisions += 1
                lead_hit_decisions += int(bool(hits))

    def average_delta(field: str) -> float:
        return mean(
            float(forced.get(field, 0)) - float(p0.get(field, 0))
            for p0, forced in zip(p0_rows, forced_rows)
        )

    p0_wins = sum(int(row.get("won", 0) == 1) for row in p0_rows)
    forced_wins = sum(int(row.get("won", 0) == 1) for row in forced_rows)
    count = len(pairs)
    return {
        "schema": "pokechamp-forced-evolution-analysis-v1",
        "exploratory_only": True,
        "promotion_eligible": False,
        "paired_cells": count,
        "p0_wins": p0_wins,
        "forced_wins": forced_wins,
        "p0_win_rate": p0_wins / count,
        "forced_win_rate": forced_wins / count,
        "win_rate_delta": (forced_wins - p0_wins) / count,
        "win_rate_delta_pp": 100.0 * (forced_wins - p0_wins) / count,
        "discordant_forced_win": positive,
        "discordant_p0_win": negative,
        "exact_mcnemar_p": _exact_mcnemar_p(positive, negative),
        "mean_survivor_difference_delta": average_delta("survivor_difference"),
        "mean_turn_delta": average_delta("turns"),
        "mean_token_delta": average_delta("prompt_tokens")
        + average_delta("completion_tokens"),
        "mean_call_delta": average_delta("llm_calls"),
        "mean_elapsed_seconds_delta": average_delta("elapsed_seconds"),
        "mean_l4_hit_rate_forced": mean(
            float(row.get("memory_l4_hit_rate", 0.0)) for row in forced_rows
        ),
        "mean_l5_hit_rate_forced": mean(
            float(row.get("memory_l5_hit_rate", 0.0)) for row in forced_rows
        ),
        "forced_skill_count": len(forced_ids),
        "forced_skill_ids": sorted(forced_ids),
        "retrieved_forced_skill_ids": sorted(hit_skill_ids),
        "forced_skill_retrieval_coverage": (
            len(hit_skill_ids) / len(forced_ids) if forced_ids else 0.0
        ),
        "forced_skill_decision_hit_rate": (
            forced_hit_decisions / decision_count if decision_count else 0.0
        ),
        "lead_forced_skill_hit_rate": (
            lead_hit_decisions / lead_decisions if lead_decisions else 0.0
        ),
        "interpretation": (
            "Direction-finding diagnostic only; TRAIN-derived evaluation and the "
            "small paired sample cannot support promotion or a population claim."
        ),
    }


@dataclass(frozen=True, slots=True)
class ForcedDiagnosticConfig:
    project_root: Path
    root: Path
    source_snapshot_root: Path
    p0_hash: str
    train_manifest: Path
    authoring_protected_ledger: Path
    runtime: ProtocolRuntimeConfig
    train_battles: int = 10
    eval_pairings: int = 5
    train_seed: int = 42
    eval_seeds: tuple[int, ...] = (42,)


class ForcedEvolutionDiagnostic:
    """Crash-resumable forced S_N training plus paired frozen evaluation."""

    def __init__(self, config: ForcedDiagnosticConfig) -> None:
        self.config = config
        self.project_root = config.project_root.resolve()
        self.root = config.root.resolve()
        self.source_snapshot_root = config.source_snapshot_root.resolve()
        self.train_manifest_path = config.train_manifest.resolve()
        self.ledger_path = config.authoring_protected_ledger.resolve()
        if self.root == self.source_snapshot_root or self.root.is_relative_to(
            self.source_snapshot_root
        ):
            raise ValueError("diagnostic root must be outside the source snapshot root")
        if self.root.is_relative_to(self.source_snapshot_root.parent):
            raise ValueError(
                "diagnostic root must be outside the registered experiment tree"
            )
        if self.source_snapshot_root.is_relative_to(self.root):
            raise ValueError("diagnostic root cannot contain the source snapshot root")
        self.manifest = _object(self.train_manifest_path)
        pairing_count = _validate_train_manifest(self.manifest)
        if (
            config.train_battles <= 0
            or config.eval_pairings < 0
            or config.train_battles + config.eval_pairings > pairing_count
        ):
            raise ValueError("diagnostic TRAIN/evaluation counts exceed the manifest")
        if (
            not config.eval_seeds
            or any(type(seed) is not int for seed in config.eval_seeds)
            or len(set(config.eval_seeds)) != len(config.eval_seeds)
        ):
            raise ValueError(
                "diagnostic evaluation seeds must be unique, nonempty integers"
            )
        self.ledger = ProtectedSplitLedger.from_authoring_mapping(
            _object(self.ledger_path)
        )
        manifest_ledger = _normalise_hash(self.manifest.get("protected_ledger_sha256"))
        if manifest_ledger != self.ledger.source_sha256:
            raise ValueError("TRAIN manifest and authoring ledger disagree")
        self.source_repository = SnapshotRepository(self.source_snapshot_root)
        self.source_p0 = self.source_repository.open(config.p0_hash)
        validate_p0_bundle(
            audit=self.source_p0.audit,
            episodes=self.source_p0.episodes,
            guides=self.source_p0.guides,
            skills=self.source_p0.skills,
            battle_format=config.runtime.battle_format,
        )
        self.repository = SnapshotRepository(self.root / "snapshots")
        imported = self.repository.import_store(
            self.source_p0.store_dir, lineage_id="P0", assignment_id="P0"
        )
        if imported.snapshot_hash != self.source_p0.snapshot_hash:
            raise ValueError("diagnostic P0 import changed the content address")
        self.p0 = imported
        self.runtime = config.runtime
        self.runtime.apply_registered_process_environment()
        game_version = self.p0.audit.get("game_version")
        expected_showdown_commit = (
            game_version.get("pokemon_showdown_commit")
            if isinstance(game_version, Mapping)
            else None
        )
        self.showdown_commit = _git_commit(self.runtime.showdown_dir)
        if self.showdown_commit != expected_showdown_commit:
            raise ValueError(
                "diagnostic Pokemon Showdown commit differs from P0: "
                f"{self.showdown_commit!r} != {expected_showdown_commit!r}"
            )
        self.implementation_contract_files = _diagnostic_contract_files(
            self.project_root
        )
        self.identity = self._identity()
        self.identity_hash = sha256_bytes(canonical_json_bytes(self.identity))
        _write_or_verify_json(self.root / "diagnostic.json", self.identity)
        self._write_ref(0, self.p0)

    def _identity(self) -> dict[str, Any]:
        return {
            "schema": DIAGNOSTIC_SCHEMA,
            "immutable": True,
            "registered_protocol": False,
            "promotion_eligible": False,
            "mode": DIAGNOSTIC_MODE,
            "evolution_policy": EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE,
            "project_git_commit": _git_commit(self.project_root),
            "pokemon_showdown_commit": self.showdown_commit,
            "implementation_contract_hash": _contract_hash(
                self.project_root, self.implementation_contract_files
            ),
            "implementation_contract_files": list(self.implementation_contract_files),
            "source_snapshot_root": str(self.source_snapshot_root),
            "diagnostic_snapshot_root": str((self.root / "snapshots").resolve()),
            "p0_hash": self.p0.snapshot_hash,
            "train_manifest": str(self.train_manifest_path),
            "train_manifest_sha256": sha256_file(self.train_manifest_path),
            "authoring_protected_ledger": str(self.ledger_path),
            "authoring_protected_ledger_sha256": sha256_file(self.ledger_path),
            "train_battles": self.config.train_battles,
            "train_offsets": list(range(self.config.train_battles)),
            "eval_pairings": self.config.eval_pairings,
            "eval_offsets": list(
                range(
                    self.config.train_battles,
                    self.config.train_battles + self.config.eval_pairings,
                )
            ),
            "train_seed": self.config.train_seed,
            "eval_seeds": list(self.config.eval_seeds),
            "runtime": self.runtime.to_dict(),
            "transport": {
                "endpoint_mode": "local_client",
                "local_client_url": "http://127.0.0.1:11434",
                "model": "glm-5.1:cloud",
                "direct_ollama_api": False,
            },
            "data_policy": {
                "authoring_split": "TRAIN prefix only",
                "evaluation_split": "later TRAIN offsets unseen by forced lineage",
                "dev_opened": False,
                "holdout_opened": False,
            },
        }

    def _ref_path(self, index: int) -> Path:
        return self.root / "refs" / ("P0.json" if index == 0 else f"S{index}.json")

    def _write_ref(self, index: int, snapshot: Snapshot) -> None:
        _write_or_verify_json(
            self._ref_path(index),
            {
                "schema": "pokechamp-forced-diagnostic-ref-v1",
                "diagnostic_identity_sha256": self.identity_hash,
                "evolution_policy": EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE,
                "experience_index": index,
                "snapshot_hash": snapshot.snapshot_hash,
            },
        )

    def _read_ref(self, index: int) -> Snapshot | None:
        path = self._ref_path(index)
        if not path.exists():
            return None
        value = _object(path)
        if (
            value.get("schema") != "pokechamp-forced-diagnostic-ref-v1"
            or value.get("diagnostic_identity_sha256") != self.identity_hash
            or value.get("evolution_policy") != EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE
            or value.get("experience_index") != index
        ):
            raise ValueError(f"diagnostic ref identity differs: {path}")
        snapshot = self.repository.open(str(value.get("snapshot_hash", "")))
        if snapshot.experience_index != index:
            raise ValueError(f"diagnostic ref experience index differs: {path}")
        if index > 0 and (
            snapshot.audit.get("evolution_policy")
            != EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE
            or not self.repository.is_ancestor(
                self.p0.snapshot_hash, snapshot.snapshot_hash
            )
        ):
            raise ValueError(f"diagnostic ref is not a force-active P0 child: {path}")
        return snapshot

    def _context(
        self, job: Mapping[str, Any], *, directory: Path, snapshot_hash: str
    ) -> JobContext:
        return JobContext(
            job=dict(job),
            job_dir=directory,
            manifest_path=self.train_manifest_path,
            manifest_hash=f"sha256:{sha256_file(self.train_manifest_path)}",
            snapshot_hash=snapshot_hash,
            experience_index=int(job["experience_index"]),
            result_path=directory / "battle-result.json",
            lifecycle_path=directory / "battle-lifecycle.jsonl",
            log_dir=directory / "battle",
        )

    def train(self) -> tuple[Snapshot, list[dict[str, Any]]]:
        executor = OrchestratedTrainingExecutor(
            evolution_root=self.root / "evolution",
            snapshot_root=self.root / "snapshots",
            train_manifest=self.train_manifest_path,
            runtime=self.runtime,
            protected_ledger=self.ledger,
            evolution_policy=EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE,
            require_skill_candidate=True,
            max_lineage_candidates=self.config.train_battles,
        )
        parent = self.p0
        normalized_rows: list[dict[str, Any]] = []
        p0_skill_ids = {str(skill.get("skill_id", "")) for skill in self.p0.skills}
        for index in range(1, self.config.train_battles + 1):
            prior_ref = self._read_ref(index - 1)
            if prior_ref is None or prior_ref.snapshot_hash != parent.snapshot_hash:
                raise ValueError("diagnostic snapshot chain has a missing parent ref")
            existing = self._read_ref(index)
            offset = index - 1
            job_id = f"diag-train-{index:04d}"
            job = _job_record(
                self.manifest,
                job_id=job_id,
                phase="diagnostic_train",
                arm="FORCED_EVOLVE",
                offset=offset,
                seed=self.config.train_seed,
                experience_index=index,
                snapshot_hash=parent.snapshot_hash,
                writes_store=True,
            )
            assignment = Assignment(
                assignment_id=job_id,
                lineage_id=LINEAGE_ID,
                experience_index=index,
                pairing_id=str(job["matchup_id"]),
                team_offset=offset,
                seed=self.config.train_seed,
                parent_hash=parent.snapshot_hash,
                split="train",
                player_team_fingerprint=str(job["player_packed_sha256"]),
                opponent_team_fingerprint=str(job["opponent_packed_sha256"]),
                manifest_path=str(self.train_manifest_path),
                manifest_hash=f"sha256:{sha256_file(self.train_manifest_path)}",
                metadata={
                    "diagnostic": True,
                    "diagnostic_identity_sha256": self.identity_hash,
                    "evolution_policy": EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE,
                },
            )
            directory = self.root / "training" / "jobs" / job_id
            context = self._context(
                job, directory=directory, snapshot_hash=parent.snapshot_hash
            )
            execution = executor.run(context, assignment)
            if execution.child_hash is None or execution.postrun is None:
                raise ValueError("forced training did not publish a child snapshot")
            child = self.repository.open(execution.child_hash)
            if existing is not None and existing.snapshot_hash != child.snapshot_hash:
                raise ValueError("resumed diagnostic child differs from frozen ref")
            new_skill_ids = {
                str(skill.get("skill_id", "")) for skill in child.skills
            } - {str(skill.get("skill_id", "")) for skill in parent.skills}
            if len(new_skill_ids) != 1:
                raise ValueError("forced training must add exactly one active skill")
            new_skill = next(
                skill
                for skill in child.skills
                if str(skill.get("skill_id", "")) in new_skill_ids
            )
            if new_skill.get("status") != "active" or not new_skill_ids.isdisjoint(
                p0_skill_ids
            ):
                raise ValueError("forced training added a non-active/colliding skill")
            if execution.postrun.get("candidate_disposition") != "forced_active":
                raise ValueError("forced training candidate was not directly activated")
            envelope = dict(execution.envelope)
            envelope["postrun"] = dict(execution.postrun)
            row = normalize_runner_result(job, envelope)
            _assert_clean_result(row)
            normalized_path = directory / "normalized.json"
            _write_or_verify_json(normalized_path, row)
            normalized_rows.append(row)
            self._write_ref(index, child)
            parent = child
        return parent, normalized_rows

    def evaluate(
        self, forced: Snapshot, forced_skill_ids: Sequence[str]
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        if self.config.eval_pairings == 0:
            return [], {
                "schema": "pokechamp-forced-evolution-analysis-v1",
                "exploratory_only": True,
                "promotion_eligible": False,
                "paired_cells": 0,
                "forced_skill_ids": sorted(forced_skill_ids),
                "interpretation": "Training-only smoke; no win-rate estimate.",
            }
        executor = SubprocessProtocolExecutor(
            root=self.root / "evaluation",
            snapshot_root=self.root / "snapshots",
            runtime=self.runtime,
        )
        rows: list[dict[str, Any]] = []
        for seed_position, seed in enumerate(self.config.eval_seeds):
            for pairing_index in range(self.config.eval_pairings):
                offset = self.config.train_battles + pairing_index
                for arm in _evaluation_arm_order(seed_position, pairing_index):
                    snapshot = self.p0 if arm == "P0" else forced
                    job_id = f"diag-eval-s{seed}-p{pairing_index:02d}-{arm.lower()}"
                    job = _job_record(
                        self.manifest,
                        job_id=job_id,
                        phase="diagnostic_eval",
                        arm=arm,
                        offset=offset,
                        seed=seed,
                        experience_index=self.config.train_battles,
                        snapshot_hash=snapshot.snapshot_hash,
                        writes_store=False,
                    )
                    directory = self.root / "evaluation" / "jobs" / job_id
                    context = self._context(
                        job,
                        directory=directory,
                        snapshot_hash=snapshot.snapshot_hash,
                    )
                    execution = executor.run(context)
                    row = normalize_runner_result(job, execution.envelope)
                    _assert_clean_result(row)
                    _write_or_verify_json(directory / "normalized.json", row)
                    rows.append(row)
        result_bytes = b"".join(
            canonical_json_bytes(row, newline=True)
            for row in sorted(rows, key=lambda item: str(item["job_id"]))
        )
        _write_or_verify_bytes(self.root / "evaluation" / "results.jsonl", result_bytes)
        analysis = analyze_forced_evaluation(rows, forced_skill_ids)
        _write_or_verify_json(self.root / "analysis.json", analysis)
        return rows, analysis

    def run(self) -> dict[str, Any]:
        forced, train_rows = self.train()
        p0_skill_ids = {str(skill.get("skill_id", "")) for skill in self.p0.skills}
        forced_skill_ids = sorted(
            str(skill.get("skill_id", ""))
            for skill in forced.skills
            if str(skill.get("skill_id", "")) not in p0_skill_ids
        )
        if len(forced_skill_ids) != self.config.train_battles:
            raise ValueError("forced lineage did not retain one skill per battle")
        _rows, analysis = self.evaluate(forced, forced_skill_ids)
        summary = {
            "schema": "pokechamp-forced-evolution-diagnostic-result-v1",
            "diagnostic_identity_sha256": self.identity_hash,
            "status": "complete",
            "promotion_eligible": False,
            "p0_hash": self.p0.snapshot_hash,
            "forced_snapshot_hash": forced.snapshot_hash,
            "forced_experience_index": forced.experience_index,
            "training_battles": len(train_rows),
            "advisory_mechanics_failures": sum(
                int(row.get("mechanics_validation_failures", 0)) for row in train_rows
            ),
            "evaluation_battles": (
                self.config.eval_pairings * len(self.config.eval_seeds) * 2
            ),
            "forced_skill_ids": forced_skill_ids,
            "analysis": analysis,
        }
        _write_or_verify_json(self.root / "complete.json", summary)
        return summary


__all__ = [
    "DIAGNOSTIC_MODE",
    "DIAGNOSTIC_SCHEMA",
    "ForcedDiagnosticConfig",
    "ForcedEvolutionDiagnostic",
    "analyze_forced_evaluation",
]
