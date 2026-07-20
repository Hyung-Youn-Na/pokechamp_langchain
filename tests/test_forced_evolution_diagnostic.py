from __future__ import annotations

import json
import hashlib
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from pokechamp.memory.forced_diagnostic import (
    ForcedEvolutionDiagnostic,
    _assert_clean_result,
    _diagnostic_contract_files,
    _evaluation_arm_order,
    _pairing_id,
    analyze_forced_evaluation,
)
from pokechamp.memory.evolution.runner import RunnerContractError
from pokechamp.memory.protocol import (
    OrchestratedTrainingExecutor,
    _run_orchestrator_assignment,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_diagnostic_pairing_id_matches_prefixed_frozen_contract():
    player = "a" * 64
    opponent = "b" * 64
    expected = (
        "matchup:"
        + hashlib.sha256(f"sha256:{player}>sha256:{opponent}".encode()).hexdigest()
    )

    assert _pairing_id(player, f"sha256:{opponent}") == expected


def test_diagnostic_evaluation_crosses_arm_order_within_one_seed():
    assert _evaluation_arm_order(0, 0) == ("P0", "FORCED")
    assert _evaluation_arm_order(0, 1) == ("FORCED", "P0")
    assert _evaluation_arm_order(1, 0) == ("FORCED", "P0")
    assert _evaluation_arm_order(1, 1) == ("P0", "FORCED")


def test_diagnostic_contract_covers_transitive_runtime_files():
    files = set(_diagnostic_contract_files(PROJECT_ROOT))

    assert {
        "common.py",
        "pyproject.toml",
        "uv.lock",
        "pokechamp/memory/evaluation.py",
        "pokechamp/memory/evolution/models.py",
        "pokechamp/memory/evolution/snapshots.py",
        "scripts/exp/run_forced_evolution_diagnostic.py",
    } <= files


def _row(*, seed: int, matchup: str, arm: str, won: int, survivors: int) -> dict:
    return {
        "lineage_seed": seed,
        "matchup_id": matchup,
        "arm": arm,
        "won": won,
        "survivor_difference": survivors,
        "turns": 10,
        "prompt_tokens": 100,
        "completion_tokens": 20,
        "llm_calls": 5,
        "elapsed_seconds": 30,
        "memory_l4_hit_rate": 0.5 if arm == "FORCED" else 0.0,
        "memory_l5_hit_rate": 0.75 if arm == "FORCED" else 0.5,
        "artifacts": {},
    }


def test_forced_diagnostic_analysis_is_paired_and_never_promotion_eligible():
    rows = [
        _row(seed=42, matchup="m1", arm="P0", won=0, survivors=-1),
        _row(seed=42, matchup="m1", arm="FORCED", won=1, survivors=2),
        _row(seed=42, matchup="m2", arm="P0", won=1, survivors=1),
        _row(seed=42, matchup="m2", arm="FORCED", won=0, survivors=-2),
        _row(seed=7, matchup="m3", arm="P0", won=0, survivors=-3),
        _row(seed=7, matchup="m3", arm="FORCED", won=1, survivors=1),
    ]

    result = analyze_forced_evaluation(rows, ["forced-1", "forced-2"])

    assert result["paired_cells"] == 3
    assert result["p0_wins"] == 1
    assert result["forced_wins"] == 2
    assert result["win_rate_delta_pp"] == pytest.approx(100 / 3)
    assert result["discordant_forced_win"] == 2
    assert result["discordant_p0_win"] == 1
    assert result["promotion_eligible"] is False
    assert result["exploratory_only"] is True


def test_forced_diagnostic_analysis_rejects_unpaired_rows():
    with pytest.raises(ValueError, match="incomplete"):
        analyze_forced_evaluation(
            [_row(seed=42, matchup="m1", arm="FORCED", won=1, survivors=1)],
            [],
        )


def test_forced_diagnostic_rejects_wrong_evaluation_snapshot():
    with pytest.raises(ValueError, match="memory snapshot mismatch"):
        _assert_clean_result(
            {
                "finished": True,
                "outcome": "win",
                "expected_memory_snapshot_hash": "a" * 64,
                "memory_snapshot_hash": "b" * 64,
            }
        )


def test_forced_training_keeps_mechanics_failure_as_advisory_only():
    digest = "a" * 64
    _assert_clean_result(
        {
            "phase": "diagnostic_train",
            "finished": True,
            "outcome": "win",
            "expected_memory_snapshot_hash": digest,
            "memory_snapshot_hash": digest,
            "mechanics_validation_failures": 1,
        }
    )

    with pytest.raises(ValueError, match="mechanics_validation_failures"):
        _assert_clean_result(
            {
                "phase": "diagnostic_eval",
                "finished": True,
                "outcome": "win",
                "expected_memory_snapshot_hash": digest,
                "memory_snapshot_hash": digest,
                "mechanics_validation_failures": 1,
            }
        )


def test_forced_complete_sums_advisory_mechanics_telemetry(tmp_path, monkeypatch):
    diagnostic = ForcedEvolutionDiagnostic.__new__(ForcedEvolutionDiagnostic)
    diagnostic.config = SimpleNamespace(
        train_battles=2,
        eval_pairings=0,
        eval_seeds=(42,),
    )
    diagnostic.root = tmp_path
    diagnostic.identity_hash = "i" * 64
    diagnostic.p0 = SimpleNamespace(snapshot_hash="p" * 64, skills=())
    forced = SimpleNamespace(
        snapshot_hash="f" * 64,
        experience_index=2,
        skills=(
            {"skill_id": "forced-1"},
            {"skill_id": "forced-2"},
        ),
    )
    train_rows = [
        {"mechanics_validation_failures": 1},
        {"mechanics_validation_failures": 2},
    ]
    analysis = {
        "schema": "pokechamp-forced-evolution-analysis-v1",
        "promotion_eligible": False,
    }
    monkeypatch.setattr(diagnostic, "train", lambda: (forced, train_rows))
    monkeypatch.setattr(
        diagnostic,
        "evaluate",
        lambda snapshot, skill_ids: ([], analysis),
    )

    summary = diagnostic.run()

    assert summary["advisory_mechanics_failures"] == 3
    assert (
        json.loads((tmp_path / "complete.json").read_text())[
            "advisory_mechanics_failures"
        ]
        == 3
    )


def test_registered_training_executor_cannot_force_candidates_in_gated_mode(
    tmp_path,
):
    with pytest.raises(ValueError, match="gated evolution"):
        OrchestratedTrainingExecutor(
            evolution_root=tmp_path / "evolution",
            snapshot_root=tmp_path / "snapshots",
            train_manifest=tmp_path / "train.json",
            runtime=object(),
            protected_ledger=object(),
            evolution_policy="gated",
            require_skill_candidate=True,
        )


class _FakePostrunJournal:
    def __init__(self):
        self.events = []

    def for_assignment(self, assignment_id):
        return [
            event for event in self.events if event["assignment_id"] == assignment_id
        ]


def test_executor_does_not_reclassify_runner_contract_error_as_postrun():
    assignment = SimpleNamespace(assignment_id="A33")

    class Orchestrator:
        def __init__(self):
            self.journal = _FakePostrunJournal()
            self.calls = 0

        def run_assignment(self, value):
            self.calls += 1
            raise RunnerContractError("prompt telemetry cardinality mismatch")

    orchestrator = Orchestrator()

    with pytest.raises(RunnerContractError, match="cardinality mismatch"):
        _run_orchestrator_assignment(orchestrator, assignment)

    assert orchestrator.calls == 1


def test_executor_retries_only_after_durable_postrun_failure_event():
    assignment = SimpleNamespace(assignment_id="A12")

    class Orchestrator:
        def __init__(self):
            self.journal = _FakePostrunJournal()
            self.calls = 0

        def run_assignment(self, value):
            self.calls += 1
            if self.calls == 1:
                self.journal.events.append(
                    {
                        "assignment_id": value.assignment_id,
                        "event_type": "postrun_attempt_failed",
                    }
                )
                raise RuntimeError("author response was empty")
            return "published"

    orchestrator = Orchestrator()

    assert _run_orchestrator_assignment(orchestrator, assignment) == "published"
    assert orchestrator.calls == 2


def test_diagnostic_plan_declares_local_client_and_exact_battle_budget(tmp_path):
    command = [
        sys.executable,
        str(PROJECT_ROOT / "scripts/exp/run_forced_evolution_diagnostic.py"),
        "--root",
        str(tmp_path / "diagnostic"),
        "--source-snapshot-root",
        str(tmp_path / "source"),
        "--p0-hash",
        "a" * 64,
        "--train-manifest",
        str(tmp_path / "train.json"),
        "--authoring-protected-ledger",
        str(tmp_path / "ledger.json"),
        "--train-battles",
        "10",
        "--eval-pairings",
        "5",
        "--eval-seeds",
        "42",
        "7",
        "--plan-only",
    ]
    completed = subprocess.run(
        command,
        cwd=PROJECT_ROOT,
        env={**os.environ, "PYTHONPATH": str(PROJECT_ROOT)},
        check=True,
        capture_output=True,
        text=True,
    )

    result = json.loads(completed.stdout.splitlines()[-1])
    assert result["live_battles"] == 30
    assert result["transport"] == {
        "direct_ollama_api": False,
        "endpoint_mode": "local_client",
        "local_client_url": "http://127.0.0.1:11434",
        "gameplay_model": "ollama/glm-5.1:cloud",
        "gameplay_num_ctx": 202_752,
        "gameplay_num_predict": 131_072,
        "author_model": "ollama/glm-5.2:cloud",
        "author_thinking": "max",
        "author_num_ctx": 1_000_000,
        "author_num_predict": 131_072,
        "request_timeout_seconds": 3600,
    }
    assert result["promotion_eligible"] is False
