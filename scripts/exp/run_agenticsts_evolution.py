#!/usr/bin/env python3
"""Run or render the frozen 326-battle AgenticSTS evolution protocol."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
STARTUP_PYTHONHASHSEED = os.environ.get("PYTHONHASHSEED")
STARTUP_PYTHONPATH = os.environ.get("PYTHONPATH")
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
load_dotenv(PROJECT_ROOT / ".env")

from pokechamp.memory.evolution.artifacts import read_json, sha256_file  # noqa: E402
from pokechamp.memory.evolution.models import ProtectedSplitLedger  # noqa: E402
from pokechamp.memory.evolution.snapshots import SnapshotRepository  # noqa: E402
from pokechamp.memory.protocol import (  # noqa: E402
    AgenticSTSProtocolController,
    OrchestratedTrainingExecutor,
    ProtocolFrozenArtifacts,
    ProtocolManifests,
    ProtocolRuntimeConfig,
    SubprocessProtocolExecutor,
)
from pokechamp.memory.splits import build_authoring_protected_ledger  # noqa: E402
from poke_env.player.team_util import load_fixed_manifest  # noqa: E402


def _object(path: Path) -> Mapping[str, Any]:
    value = read_json(path)
    if not isinstance(value, Mapping):
        raise ValueError(f"expected JSON object: {path}")
    return value


def _contract_hash(root: Path, relative_paths: Sequence[str]) -> str:
    digest = hashlib.sha256()
    for relative in sorted(relative_paths):
        path = root / relative
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"contract file missing: {path}")
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--protocol-root", type=Path, required=True)
    parser.add_argument("--schedule", type=Path, required=True)
    parser.add_argument("--train-manifest", type=Path, required=True)
    parser.add_argument("--dev-manifest", type=Path, required=True)
    parser.add_argument("--holdout-manifest", type=Path, required=True)
    parser.add_argument("--snapshot-root", type=Path, required=True)
    parser.add_argument("--p0-hash", required=True)
    parser.add_argument("--protected-ledger", type=Path, required=True)
    parser.add_argument("--authoring-protected-ledger", type=Path, required=True)
    parser.add_argument("--pool-ledger", type=Path, required=True)
    parser.add_argument("--showdown-legality", type=Path, required=True)
    parser.add_argument("--frozen-artifact-manifest", type=Path, required=True)
    parser.add_argument("--evolution-root", type=Path)
    parser.add_argument(
        "--script",
        type=Path,
        default=PROJECT_ROOT / "scripts/battles/local_1v1_langchain.py",
    )
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--cwd", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--timeout-seconds", type=int, default=4 * 60 * 60)
    parser.add_argument("--player-backend", default="ollama/glm-5.1:cloud")
    parser.add_argument("--player-model-version")
    parser.add_argument("--player-name", default="pokechamp")
    parser.add_argument("--player-prompt-algo", default="react")
    parser.add_argument("--opponent-name", default="abyssal")
    parser.add_argument("--battle-format", default="gen9ou")
    parser.add_argument("--temperature", type=float, default=0.3)
    parser.add_argument("--player-max-tokens", type=int, default=8192)
    parser.add_argument("--max-tool-calls", type=int, default=5)
    parser.add_argument(
        "--enable-llm-lead-selection",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    parser.add_argument(
        "--runner-arg",
        action="append",
        default=[],
        help="Additional battle-runner token; repeat once per token.",
    )
    parser.add_argument("--author-backend")
    parser.add_argument("--author-model-version")
    parser.add_argument("--author-temperature", type=float, default=0.3)
    parser.add_argument("--author-prompt-hash")
    parser.add_argument("--author-max-tokens", type=int, default=4096)
    parser.add_argument(
        "--showdown-dir", type=Path, default=PROJECT_ROOT / "pokemon-showdown"
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--dry-run-output",
        type=Path,
        help="Optional JSON output path; stdout is always emitted.",
    )
    return parser


def _preflight_active_team_cache(manifests: ProtocolManifests) -> None:
    """Verify all 130 selected raw/packed teams before Gate 0 can start."""

    for split, path in manifests.as_dict().items():
        try:
            load_fixed_manifest(path)
        except (OSError, TypeError, ValueError) as exc:
            raise ValueError(
                f"active team pool preflight failed for {split}: {exc}"
            ) from exc


def _build_controller(args: argparse.Namespace) -> AgenticSTSProtocolController:
    if STARTUP_PYTHONHASHSEED != "0":
        raise ValueError("launch run_agenticsts_evolution.py with PYTHONHASHSEED=0")
    if STARTUP_PYTHONPATH is not None:
        raise ValueError("launch run_agenticsts_evolution.py with PYTHONPATH unset")
    protocol_root = args.protocol_root.resolve()
    snapshot_root = args.snapshot_root.resolve()
    manifests = ProtocolManifests(
        args.train_manifest.resolve(),
        args.dev_manifest.resolve(),
        args.holdout_manifest.resolve(),
    )
    _preflight_active_team_cache(manifests)
    frozen_artifacts = ProtocolFrozenArtifacts(
        pool_ledger=args.pool_ledger.resolve(),
        showdown_legality=args.showdown_legality.resolve(),
        artifact_manifest=args.frozen_artifact_manifest.resolve(),
    )
    schedule = _object(args.schedule.resolve())
    prior_ledger_path = args.protected_ledger.resolve()
    prior_ledger = _object(prior_ledger_path)
    manifest_values = {
        "dev": _object(manifests.dev),
        "holdout": _object(manifests.holdout),
    }
    effective_ledger = build_authoring_protected_ledger(
        prior_ledger,
        manifest_values,
        prior_ledger_sha256=sha256_file(prior_ledger_path),
    )
    frozen_authoring = (
        _object(args.authoring_protected_ledger.resolve())
        if args.authoring_protected_ledger
        else None
    )
    contract_files = (
        "pokechamp/agents/react_agent.py",
        "pokechamp/agents/common.py",
        "pokechamp/langchain_player.py",
        "pokechamp/prompts.py",
    )
    author_backend = args.author_backend or args.player_backend
    author_model_version = args.author_model_version or author_backend
    author_prompt_hash = args.author_prompt_hash or _contract_hash(
        PROJECT_ROOT, ("pokechamp/memory/evolution/authoring.py",)
    )
    runtime = ProtocolRuntimeConfig(
        project_root=PROJECT_ROOT,
        script=args.script.resolve(),
        python=args.python,
        cwd=args.cwd.resolve(),
        timeout_seconds=args.timeout_seconds,
        player_backend=args.player_backend,
        player_model_version=args.player_model_version or args.player_backend,
        player_name=args.player_name,
        player_prompt_algo=args.player_prompt_algo,
        opponent_name=args.opponent_name,
        battle_format=args.battle_format,
        temperature=args.temperature,
        player_max_tokens=args.player_max_tokens,
        max_tool_calls=args.max_tool_calls,
        enable_llm_lead_selection=args.enable_llm_lead_selection,
        runner_args=tuple(args.runner_arg),
        prompt_contract_files=contract_files,
        showdown_dir=args.showdown_dir.resolve(),
        author_backend=author_backend,
        author_model_version=author_model_version,
        author_temperature=args.author_temperature,
        author_prompt_hash=author_prompt_hash,
        author_max_tokens=args.author_max_tokens,
    )
    runtime.apply_registered_process_environment()
    frozen = SubprocessProtocolExecutor(
        root=protocol_root,
        snapshot_root=snapshot_root,
        runtime=runtime,
    )
    fixed_evolution_root = protocol_root / "evolution"
    if args.evolution_root and args.evolution_root.resolve() != fixed_evolution_root:
        raise ValueError("--evolution-root is fixed to PROTOCOL_ROOT/evolution")
    training = OrchestratedTrainingExecutor(
        evolution_root=fixed_evolution_root,
        snapshot_root=snapshot_root,
        train_manifest=manifests.train,
        runtime=runtime,
        protected_ledger=ProtectedSplitLedger.from_mapping(
            effective_ledger, source_sha256=sha256_file(prior_ledger_path)
        ),
    )
    return AgenticSTSProtocolController(
        root=protocol_root,
        schedule=schedule,
        manifests=manifests,
        frozen_artifacts=frozen_artifacts,
        snapshots=SnapshotRepository(snapshot_root),
        p0_hash=args.p0_hash,
        prior_protected_ledger=prior_ledger,
        prior_protected_ledger_sha256=sha256_file(prior_ledger_path),
        runtime=runtime,
        frozen_executor=frozen,
        training_executor=training,
        authoring_protected_ledger=frozen_authoring,
        schedule_path=args.schedule.resolve(),
        prior_protected_ledger_path=prior_ledger_path,
        authoring_protected_ledger_path=(
            args.authoring_protected_ledger.resolve()
            if args.authoring_protected_ledger
            else None
        ),
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        controller = _build_controller(args)
        if args.dry_run:
            payload: Mapping[str, Any] = {
                "schema": "pokechamp-agenticsts-command-render-v1",
                "dry_run": True,
                "scheduled_battles": 326,
                "process_commands": 317,
                "commands": controller.render_all_commands(),
            }
            if args.dry_run_output:
                output = args.dry_run_output.resolve()
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text(
                    json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True)
                    + "\n",
                    encoding="utf-8",
                )
        else:
            payload = controller.run()
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 0
    except Exception as exc:
        print(
            json.dumps(
                {"error": type(exc).__name__, "detail": str(exc)},
                ensure_ascii=False,
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
