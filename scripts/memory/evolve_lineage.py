#!/usr/bin/env python3
"""Operate one immutable Pokemon memory-evolution assignment at a time."""

from __future__ import annotations

import argparse
import json
import math
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from pokechamp.memory.evolution.authoring import (  # noqa: E402
    DurableModelAuthor,
    DurableModelReplayJudge,
    DurableResponseStore,
    LangChainJsonTextModel,
    ModelIdentity,
    assert_same_backbone,
)
from pokechamp.memory.evolution.artifacts import read_json, read_jsonl  # noqa: E402
from pokechamp.memory.evolution.gates import (  # noqa: E402
    BuiltinPokemonMechanicsValidator,
)
from pokechamp.memory.evolution.models import (  # noqa: E402
    Assignment,
    ProtectedSplitLedger,
    RunnerPaths,
)
from pokechamp.memory.evolution.orchestrator import (  # noqa: E402
    EvolutionOrchestrator,
)
from pokechamp.memory.evolution.postbattle import (  # noqa: E402
    EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE,
    EVOLUTION_POLICY_GATED,
    PostBattleUpdater,
)
from pokechamp.memory.evolution.runner import (  # noqa: E402
    SubprocessBattleRunner,
    SubprocessRunnerConfig,
)
from pokechamp.memory.evolution.snapshots import (  # noqa: E402
    SnapshotRepository,
)


def _object(path: Path) -> Mapping[str, Any]:
    value = read_json(path)
    if not isinstance(value, Mapping):
        raise ValueError(f"expected JSON object: {path}")
    return value


def _assignment(path: Path) -> Assignment:
    return Assignment.from_mapping(_object(path))


def _print_json(value: Mapping[str, Any]) -> None:
    print(json.dumps(dict(value), sort_keys=True, separators=(",", ":")))


def _runner_paths(root: Path, assignment: Assignment) -> RunnerPaths:
    safe = "".join(
        char if char.isalnum() or char in "-_" else "_"
        for char in assignment.lineage_id
    )
    if not safe:
        raise ValueError("lineage_id has no safe path component")
    assignment_dir = (
        root / "lineages" / safe / "assignments" / f"{assignment.experience_index:04d}"
    )
    return RunnerPaths(
        assignment_dir=assignment_dir,
        result_path=assignment_dir / "battle-result.json",
        lifecycle_path=assignment_dir / "battle-lifecycle.jsonl",
        log_dir=assignment_dir / "battle",
    )


def _runner(args: argparse.Namespace) -> SubprocessBattleRunner:
    if not math.isfinite(args.temperature):
        raise ValueError("--temperature must be finite")
    if args.player_max_tokens <= 0 or args.max_tool_calls < 0:
        raise ValueError("gameplay token/tool limits are invalid")
    runner_args = tuple(args.runner_arg or ())
    pinned_flags = (
        frozenset(
            {
                "--player_backend",
                "--player_name",
                "--player_prompt_algo",
                "--opponent_name",
                "--battle_format",
                "--temperature",
                "--max_tokens",
                "--max_tool_calls",
                "--enable_llm_lead_selection",
                "--no-enable_llm_lead_selection",
            }
        )
        | SubprocessBattleRunner._RESERVED
    )
    supplied_flags = {
        str(token).split("=", 1)[0]
        for token in runner_args
        if str(token).startswith("--")
    }
    unsafe = {
        supplied
        for supplied in supplied_flags
        if any(owned.startswith(supplied) for owned in pinned_flags)
    }
    if unsafe:
        raise ValueError(
            f"--runner-arg contains live-authoring-owned flags: {sorted(unsafe)}"
        )
    base_args = [
        "--player_backend",
        args.player_backend,
        "--player_name",
        args.player_name,
        "--player_prompt_algo",
        args.player_prompt_algo,
        "--opponent_name",
        args.opponent_name,
        "--battle_format",
        args.battle_format,
        "--temperature",
        str(args.temperature),
        "--max_tokens",
        str(args.player_max_tokens),
        "--max_tool_calls",
        str(args.max_tool_calls),
    ]
    if args.enable_llm_lead_selection:
        base_args.append("--enable_llm_lead_selection")
    base_args.extend(runner_args)
    config = SubprocessRunnerConfig(
        snapshot_root=args.snapshot_root.resolve(),
        team_manifest=args.team_manifest.resolve(),
        script=args.script,
        python=args.python,
        cwd=args.cwd,
        timeout_seconds=args.timeout_seconds,
        memory_layers=args.memory_layers,
        base_args=tuple(base_args),
    )
    return SubprocessBattleRunner(config)


def _verify_showdown_pin(source: Path, showdown_dir: Path) -> str:
    audit = _object(source / "audit.json")
    game_version = audit.get("game_version")
    if not isinstance(game_version, Mapping):
        raise ValueError("P0 audit has no game_version object")
    expected = str(game_version.get("pokemon_showdown_commit", ""))
    if len(expected) != 40:
        raise ValueError("P0 audit has no full Pokemon Showdown commit")
    completed = subprocess.run(
        ["git", "-C", str(showdown_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    actual = completed.stdout.strip()
    if actual != expected:
        raise ValueError(
            f"Pokemon Showdown L3 commit mismatch: {actual!r} != {expected!r}"
        )
    return actual


def bootstrap_p0(args: argparse.Namespace) -> int:
    commit = _verify_showdown_pin(args.source_store, args.showdown_dir)
    from pokechamp.memory import open_read_only_memory_service

    # Parse every source record with the strict v2 store contract before any
    # content-addressed object becomes visible.
    open_read_only_memory_service(
        str(args.source_store),
        telemetry_dir=None,
        layers="none",
        strict_schema=True,
    )
    from pokechamp.memory.p0_audit import validate_p0_bundle

    raw_guides = read_json(args.source_store / "guides.json")
    raw_skills = read_json(args.source_store / "skills.json")
    if not isinstance(raw_guides, Mapping) or not isinstance(raw_skills, list):
        raise ValueError("P0 guides/skills stores have invalid containers")
    admission = validate_p0_bundle(
        audit=_object(args.source_store / "audit.json"),
        episodes=read_jsonl(args.source_store / "episodes.jsonl"),
        guides=raw_guides,
        skills=raw_skills,
    )
    repository = SnapshotRepository(args.snapshot_root)
    snapshot = repository.import_store(
        args.source_store,
        lineage_id=args.lineage_id,
        assignment_id=args.assignment_id,
    )
    _print_json(
        {
            "operation": "bootstrap-p0",
            "snapshot_hash": snapshot.snapshot_hash,
            "store_dir": str(snapshot.store_dir),
            "pokemon_showdown_commit": commit,
            "p0_admission": admission,
        }
    )
    return 0


def verify_snapshot(args: argparse.Namespace) -> int:
    snapshot = SnapshotRepository(args.snapshot_root).open(args.snapshot)
    _print_json(
        {
            "operation": "verify",
            "snapshot_hash": snapshot.snapshot_hash,
            "parent_hash": snapshot.parent_hash,
            "experience_index": snapshot.experience_index,
            "store_dir": str(snapshot.store_dir),
        }
    )
    return 0


def derive_arm(args: argparse.Namespace) -> int:
    snapshot = SnapshotRepository(args.snapshot_root).derive_arm_snapshot(
        args.parent_p0, args.evolved_s30, args.arm
    )
    _print_json(
        {
            "operation": "derive-arm",
            "arm": args.arm,
            "snapshot_hash": snapshot.snapshot_hash,
            "parent_hash": snapshot.parent_hash,
            "store_dir": str(snapshot.store_dir),
        }
    )
    return 0


def run_assignment(args: argparse.Namespace) -> int:
    assignment = _assignment(args.assignment)
    evolution_policy = {
        "gated": EVOLUTION_POLICY_GATED,
        "forced_efficacy": EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE,
    }[args.evolution_admission_mode]
    if evolution_policy == EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE and (
        assignment.metadata.get("evolution_policy") != evolution_policy
        or assignment.metadata.get("diagnostic") is not True
    ):
        raise ValueError(
            "forced_efficacy requires a diagnostic assignment bound to its policy"
        )
    assert_same_backbone(args.author_backend, args.player_backend)
    runner = _runner(args)
    paths = _runner_paths(args.evolution_root, assignment)
    command = runner.build_command(assignment, paths)
    if args.dry_run:
        _print_json(
            {
                "operation": "run-assignment",
                "dry_run": True,
                "assignment_id": assignment.assignment_id,
                "command": command,
                "shell_command": shlex.join(command),
                "evolution_admission_mode": args.evolution_admission_mode,
            }
        )
        return 0
    if args.authoring_protected_ledger is None:
        raise ValueError(
            "--authoring-protected-ledger is required for a live assignment"
        )
    manifest = _object(Path(assignment.manifest_path))
    expected_ledger_hash = str(manifest.get("protected_ledger_sha256", ""))
    ledger = ProtectedSplitLedger.from_authoring_mapping(
        _object(args.authoring_protected_ledger)
    )
    if (
        not expected_ledger_hash
        or expected_ledger_hash.removeprefix("sha256:").lower() != ledger.source_sha256
    ):
        raise ValueError("authoring ledger source digest does not match TRAIN manifest")
    identity = ModelIdentity(
        backend=args.author_backend,
        model_version=args.author_model_version,
        temperature=args.author_temperature,
        prompt_hash=args.author_prompt_hash,
    )
    response_store = DurableResponseStore(
        paths.assignment_dir / "postrun" / "raw-model-responses",
        identity,
    )
    model = LangChainJsonTextModel(identity, max_tokens=args.author_max_tokens)
    author = DurableModelAuthor(
        model=model,
        identity=identity,
        response_store=response_store,
        require_skill_candidate=(
            evolution_policy == EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE
        ),
    )
    judge = DurableModelReplayJudge(
        model=model,
        identity=identity,
        response_store=response_store,
    )
    updater = PostBattleUpdater(
        author=author,
        mechanics=BuiltinPokemonMechanicsValidator(),
        replay_judge=judge,
        max_lineage_candidates=(
            args.max_lineage_candidates
            if args.max_lineage_candidates is not None
            else (
                30
                if evolution_policy == EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE
                else 6
            )
        ),
        evolution_policy=evolution_policy,
    )
    orchestrator = EvolutionOrchestrator(
        args.evolution_root,
        snapshots=SnapshotRepository(args.snapshot_root),
        runner=runner,
        updater=updater,
        protected_ledger=ledger,
    )
    result = orchestrator.run_assignment(assignment)
    _print_json(
        {
            "operation": "run-assignment",
            "assignment_id": result.assignment_id,
            "parent_hash": result.parent_hash,
            "child_hash": result.child_hash,
            "experience_index": result.experience_index,
            "resumed": result.resumed,
            "evolution_admission_mode": args.evolution_admission_mode,
        }
    )
    return 0


def _add_runner_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--evolution-root", type=Path, required=True)
    parser.add_argument("--snapshot-root", type=Path, required=True)
    parser.add_argument("--assignment", type=Path, required=True)
    parser.add_argument("--team-manifest", type=Path, required=True)
    parser.add_argument(
        "--script",
        type=Path,
        default=PROJECT_ROOT / "scripts/battles/local_1v1_langchain.py",
    )
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--cwd", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--timeout-seconds", type=int, default=4 * 60 * 60)
    parser.add_argument(
        "--memory-layers", choices=("none", "l4", "l5", "both"), default="both"
    )
    parser.add_argument("--player-backend", required=True)
    parser.add_argument("--player-name", default="pokechamp")
    parser.add_argument("--player-prompt-algo", default="react")
    parser.add_argument("--opponent-name", default="abyssal")
    parser.add_argument("--battle-format", default="gen9ou")
    parser.add_argument("--temperature", type=float, default=0.3)
    parser.add_argument("--player-max-tokens", type=int, default=8192)
    parser.add_argument("--max-tool-calls", type=int, default=5)
    parser.add_argument("--enable-llm-lead-selection", action="store_true")
    parser.add_argument(
        "--runner-arg",
        action="append",
        default=[],
        help="Additional battle-script token; repeat once per token.",
    )
    parser.add_argument("--author-backend", required=True)
    parser.add_argument("--author-model-version", required=True)
    parser.add_argument("--author-temperature", type=float, required=True)
    parser.add_argument("--author-prompt-hash", required=True)
    parser.add_argument("--author-max-tokens", type=int, default=4096)
    parser.add_argument("--authoring-protected-ledger", type=Path)
    parser.add_argument(
        "--evolution-admission-mode",
        choices=("gated", "forced_efficacy"),
        default="gated",
        help=(
            "Diagnostic forced_efficacy requires one valid candidate per battle "
            "and admits it directly as active; never use it for registered runs."
        ),
    )
    parser.add_argument("--max-lineage-candidates", type=int)
    parser.add_argument("--dry-run", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    bootstrap = subparsers.add_parser(
        "bootstrap-p0", help="Import an audited v2 source store as immutable P0"
    )
    bootstrap.add_argument("--snapshot-root", type=Path, required=True)
    bootstrap.add_argument("--source-store", type=Path, required=True)
    bootstrap.add_argument(
        "--showdown-dir", type=Path, default=PROJECT_ROOT / "pokemon-showdown"
    )
    bootstrap.add_argument("--lineage-id", default="P0")
    bootstrap.add_argument("--assignment-id", default="P0")
    bootstrap.set_defaults(handler=bootstrap_p0)

    verify = subparsers.add_parser("verify", help="Fully verify one snapshot")
    verify.add_argument("--snapshot-root", type=Path, required=True)
    verify.add_argument("--snapshot", required=True)
    verify.set_defaults(handler=verify_snapshot)

    derive = subparsers.add_parser(
        "derive-arm", help="Materialize/resolve M1, M2, M3, or M4"
    )
    derive.add_argument("--snapshot-root", type=Path, required=True)
    derive.add_argument("--parent-p0", required=True)
    derive.add_argument("--evolved-s30", required=True)
    derive.add_argument("--arm", choices=("M1", "M2", "M3", "M4"), required=True)
    derive.set_defaults(handler=derive_arm)

    run = subparsers.add_parser(
        "run-assignment", help="Run/resume one N=1 TRAIN assignment"
    )
    _add_runner_arguments(run)
    run.set_defaults(handler=run_assignment)
    command = subparsers.add_parser(
        "command", help="Render the exact N=1 subprocess command without running it"
    )
    _add_runner_arguments(command)
    command.set_defaults(handler=run_assignment, dry_run=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except Exception as exc:
        print(
            json.dumps(
                {
                    "error": type(exc).__name__,
                    "detail": str(exc),
                    "command": args.command,
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
