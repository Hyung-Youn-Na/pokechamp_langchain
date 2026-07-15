#!/usr/bin/env python3
"""Run an isolated force-active S_N versus P0 paired diagnostic."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Sequence

from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parents[2]
STARTUP_PYTHONHASHSEED = os.environ.get("PYTHONHASHSEED")
STARTUP_PYTHONPATH = os.environ.get("PYTHONPATH")
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
load_dotenv(PROJECT_ROOT / ".env")

from pokechamp.memory.forced_diagnostic import (  # noqa: E402
    ForcedDiagnosticConfig,
    ForcedEvolutionDiagnostic,
)
from pokechamp.memory.protocol import ProtocolRuntimeConfig  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--source-snapshot-root", type=Path, required=True)
    parser.add_argument("--p0-hash", required=True)
    parser.add_argument("--train-manifest", type=Path, required=True)
    parser.add_argument("--authoring-protected-ledger", type=Path, required=True)
    parser.add_argument("--train-battles", type=int, default=10)
    parser.add_argument("--eval-pairings", type=int, default=5)
    parser.add_argument("--train-seed", type=int, default=42)
    parser.add_argument("--eval-seeds", type=int, nargs="+", default=[42])
    parser.add_argument("--player-backend", default="ollama/glm-5.1:cloud")
    parser.add_argument("--author-backend", default="ollama/glm-5.1:cloud")
    parser.add_argument("--temperature", type=float, default=0.3)
    parser.add_argument("--author-temperature", type=float, default=0.3)
    parser.add_argument("--player-max-tokens", type=int, default=8192)
    parser.add_argument("--author-max-tokens", type=int, default=4096)
    parser.add_argument("--max-tool-calls", type=int, default=5)
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument(
        "--initialize-only",
        action="store_true",
        help="Freeze and validate the isolated diagnostic identity without battles.",
    )
    return parser


def _author_prompt_hash() -> str:
    relative = "pokechamp/memory/evolution/authoring.py"
    path = PROJECT_ROOT / relative
    digest = hashlib.sha256()
    digest.update(relative.encode("utf-8"))
    digest.update(b"\0")
    digest.update(path.read_bytes())
    digest.update(b"\0")
    return digest.hexdigest()


def _runtime(args: argparse.Namespace) -> ProtocolRuntimeConfig:
    return ProtocolRuntimeConfig(
        project_root=PROJECT_ROOT,
        script=PROJECT_ROOT / "scripts/battles/local_1v1_langchain.py",
        python=sys.executable,
        cwd=PROJECT_ROOT,
        timeout_seconds=4 * 60 * 60,
        player_backend=args.player_backend,
        player_model_version=args.player_backend,
        player_name="pokechamp",
        player_prompt_algo="react",
        opponent_name="abyssal",
        battle_format="gen9ou",
        temperature=args.temperature,
        player_max_tokens=args.player_max_tokens,
        max_tool_calls=args.max_tool_calls,
        enable_llm_lead_selection=True,
        runner_args=(),
        showdown_dir=PROJECT_ROOT / "pokemon-showdown",
        author_backend=args.author_backend,
        author_model_version=args.author_backend,
        author_temperature=args.author_temperature,
        author_prompt_hash=_author_prompt_hash(),
        author_max_tokens=args.author_max_tokens,
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    live_battles = args.train_battles + 2 * args.eval_pairings * len(args.eval_seeds)
    if args.plan_only:
        print(
            json.dumps(
                {
                    "schema": "pokechamp-forced-evolution-plan-v1",
                    "mode": "forced_efficacy",
                    "registered_protocol": False,
                    "promotion_eligible": False,
                    "train_battles": args.train_battles,
                    "eval_pairings": args.eval_pairings,
                    "eval_seeds": args.eval_seeds,
                    "live_battles": live_battles,
                    "transport": {
                        "endpoint_mode": "local_client",
                        "local_client_url": "http://127.0.0.1:11434",
                        "model": "glm-5.1:cloud",
                        "direct_ollama_api": False,
                    },
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 0
    try:
        if STARTUP_PYTHONHASHSEED != "0":
            raise ValueError("launch with PYTHONHASHSEED=0")
        if STARTUP_PYTHONPATH is not None:
            raise ValueError("launch with PYTHONPATH unset")
        if sys.flags.no_user_site != 1:
            raise ValueError("launch with PYTHONNOUSERSITE=1")
        controller = ForcedEvolutionDiagnostic(
            ForcedDiagnosticConfig(
                project_root=PROJECT_ROOT,
                root=args.root,
                source_snapshot_root=args.source_snapshot_root,
                p0_hash=args.p0_hash,
                train_manifest=args.train_manifest,
                authoring_protected_ledger=args.authoring_protected_ledger,
                runtime=_runtime(args),
                train_battles=args.train_battles,
                eval_pairings=args.eval_pairings,
                train_seed=args.train_seed,
                eval_seeds=tuple(args.eval_seeds),
            )
        )
        if args.initialize_only:
            print(
                json.dumps(
                    {
                        "schema": "pokechamp-forced-evolution-preflight-v1",
                        "status": "ready",
                        "diagnostic_identity_sha256": controller.identity_hash,
                        "p0_hash": controller.p0.snapshot_hash,
                        "live_battles": live_battles,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
            return 0
        result = controller.run()
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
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
