from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

from pokechamp.memory.evolution.snapshots import SnapshotRepository


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts/memory/evolve_lineage.py"


def _run(*args):
    return subprocess.run(
        [sys.executable, str(CLI), *map(str, args)],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )


def test_cli_bootstrap_arm_derivation_and_command_dry_run(tmp_path):
    snapshot_root = tmp_path / "snapshots"
    boot = _run(
        "bootstrap-p0",
        "--snapshot-root",
        snapshot_root,
        "--source-store",
        ROOT / "pokechamp/memory/seed/gen9ou-v2",
        "--showdown-dir",
        ROOT / "pokemon-showdown",
    )
    p0_hash = json.loads(boot.stdout)["snapshot_hash"]
    repository = SnapshotRepository(snapshot_root)
    p0 = repository.open(p0_hash)
    evolved = repository.publish(
        parent_hash=p0_hash,
        experience_index=30,
        lineage_id="L1",
        assignment_id="fixture-s30",
        episodes=(
            *p0.episodes,
            {"episode_id": "fixture-episode", "experience_index": 30},
        ),
        guides=p0.guides,
        skills=p0.skills,
        audit={"fixture": True},
        allowed_changes=frozenset({"episodes"}),
        require_one_episode=False,
        relationship="derived_arm",
    )
    arm = _run(
        "derive-arm",
        "--snapshot-root",
        snapshot_root,
        "--parent-p0",
        p0_hash,
        "--evolved-s30",
        evolved.snapshot_hash,
        "--arm",
        "M2",
    )
    arm_payload = json.loads(arm.stdout)
    assert arm_payload["arm"] == "M2"
    assert repository.open(arm_payload["snapshot_hash"]).parent_hash == p0_hash

    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}\n", encoding="utf-8")
    manifest_hash = hashlib.sha256(manifest.read_bytes()).hexdigest()
    assignment = {
        "assignment_id": "L1-1",
        "lineage_id": "L1",
        "experience_index": 1,
        "pairing_id": "pair-1",
        "team_offset": 0,
        "seed": 42,
        "parent_hash": p0_hash,
        "split": "train",
        "player_team_fingerprint": "a" * 64,
        "opponent_team_fingerprint": "b" * 64,
        "manifest_path": str(manifest),
        "manifest_hash": manifest_hash,
    }
    assignment_path = tmp_path / "assignment.json"
    assignment_path.write_text(json.dumps(assignment), encoding="utf-8")
    command = _run(
        "command",
        "--evolution-root",
        tmp_path / "evolution",
        "--snapshot-root",
        snapshot_root,
        "--assignment",
        assignment_path,
        "--team-manifest",
        manifest,
        "--player-backend",
        "ollama/glm-5.1:cloud",
        "--author-backend",
        "ollama:glm-5.1:cloud",
        "--author-model-version",
        "glm-5.1",
        "--author-temperature",
        "0.3",
        "--author-prompt-hash",
        "p" * 64,
    )
    rendered = json.loads(command.stdout)
    assert rendered["dry_run"] is True
    assert rendered["command"][rendered["command"].index("--N") + 1] == "1"
    assert (
        rendered["command"][rendered["command"].index("--memory_experience_index") + 1]
        == "1"
    )
    for flag, expected in (
        ("--player_name", "pokechamp"),
        ("--temperature", "0.3"),
        ("--max_tokens", "8192"),
        ("--max_tool_calls", "5"),
    ):
        assert rendered["command"][rendered["command"].index(flag) + 1] == expected

    override = subprocess.run(
        [
            sys.executable,
            str(CLI),
            "command",
            "--evolution-root",
            str(tmp_path / "override-evolution"),
            "--snapshot-root",
            str(snapshot_root),
            "--assignment",
            str(assignment_path),
            "--team-manifest",
            str(manifest),
            "--player-backend",
            "ollama/glm-5.1:cloud",
            "--author-backend",
            "ollama:glm-5.1:cloud",
            "--author-model-version",
            "glm-5.1",
            "--author-temperature",
            "0.3",
            "--author-prompt-hash",
            "p" * 64,
            "--runner-arg=--player_backend=google_genai:gemini-2.5-flash",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert override.returncode == 2
    assert "live-authoring-owned flags" in override.stderr

    help_result = subprocess.run(
        [sys.executable, str(CLI), "run-assignment", "--help"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "--authoring-protected-ledger" in help_result.stdout
    assert "--protected-ledger" not in help_result.stdout
