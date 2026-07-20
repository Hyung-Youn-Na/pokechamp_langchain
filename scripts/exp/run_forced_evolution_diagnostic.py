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
from pokechamp.memory.evolution.artifacts import (  # noqa: E402
    atomic_write_json,
    read_json,
)
from pokechamp.memory.evolution.authoring import (  # noqa: E402
    DurableResponseStore,
    LangChainJsonTextModel,
    ModelIdentity,
)
from pokechamp.memory.protocol import ProtocolRuntimeConfig  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--source-snapshot-root", type=Path, required=True)
    parser.add_argument("--p0-hash", required=True)
    parser.add_argument("--train-manifest", type=Path, required=True)
    parser.add_argument("--eval-manifest", type=Path)
    parser.add_argument("--authoring-protected-ledger", type=Path, required=True)
    parser.add_argument("--train-battles", type=int, default=10)
    parser.add_argument("--train-repeat-prefix", type=int)
    parser.add_argument("--eval-pairings", type=int, default=5)
    parser.add_argument("--train-seed", type=int, default=42)
    parser.add_argument("--eval-seeds", type=int, nargs="+", default=[42])
    parser.add_argument("--player-backend", default="ollama/glm-5.1:cloud")
    parser.add_argument("--author-backend", default="ollama/glm-5.2:cloud")
    parser.add_argument("--temperature", type=float, default=0.3)
    parser.add_argument("--author-temperature", type=float, default=0.3)
    parser.add_argument("--player-max-tokens", type=int, default=131_072)
    parser.add_argument("--player-num-ctx", type=int, default=202_752)
    parser.add_argument("--author-max-tokens", type=int, default=131_072)
    parser.add_argument("--author-num-ctx", type=int, default=1_000_000)
    parser.add_argument("--author-thinking", default="max")
    parser.add_argument("--max-tool-calls", type=int, default=5)
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument(
        "--initialize-only",
        action="store_true",
        help="Freeze and validate the isolated diagnostic identity without battles.",
    )
    parser.add_argument(
        "--author-smoke-only",
        action="store_true",
        help="Verify and durably record the exact strong-author transport profile.",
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
        runtime_profile="forced_diagnostic_v2",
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
        player_num_ctx=args.player_num_ctx,
        max_tool_calls=args.max_tool_calls,
        enable_llm_lead_selection=True,
        runner_args=(),
        showdown_dir=PROJECT_ROOT / "pokemon-showdown",
        author_backend=args.author_backend,
        author_model_version=args.author_backend,
        author_temperature=args.author_temperature,
        author_prompt_hash=_author_prompt_hash(),
        author_max_tokens=args.author_max_tokens,
        author_num_ctx=args.author_num_ctx,
        author_thinking=args.author_thinking,
        ollama_request_timeout_seconds=3600,
    )


def _run_author_smoke(root: Path, runtime: ProtocolRuntimeConfig) -> dict:
    runtime.apply_registered_process_environment()
    identity = ModelIdentity(
        backend=runtime.author_backend,
        model_version=runtime.author_model_version,
        temperature=runtime.author_temperature,
        prompt_hash=runtime.author_prompt_hash,
    )
    model = LangChainJsonTextModel(
        identity,
        max_tokens=runtime.author_max_tokens,
        num_ctx=runtime.author_num_ctx,
        think=runtime.author_thinking,
    )
    response_root = root.resolve() / "author-smoke" / "raw-model-responses"
    store = DurableResponseStore(response_root, identity)
    raw = store.get_or_invoke(
        "strong-author-smoke",
        system_prompt=(
            "Privately verify that 37*43 + 29*31 = 2490 before answering. "
            'Return exactly one JSON object: {"status":"ok"}. Do not add keys, '
            "Markdown, or prose. The arithmetic check must exercise the configured "
            "thinking path, but it must not appear in the final JSON."
        ),
        user_prompt="Perform the private arithmetic check and confirm the transport.",
        model=model,
    )
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("strong author smoke returned non-JSON content") from exc
    if parsed != {"status": "ok"}:
        raise ValueError("strong author smoke returned the wrong JSON object")
    record = read_json(response_root / "strong-author-smoke.json")
    metadata = record.get("response_metadata", {})
    request = record.get("request_identity", {})
    expected_request = {
        "think": "max",
        "num_ctx": 1_000_000,
        "num_predict": 131_072,
        "format": "json",
    }
    if request != expected_request:
        raise ValueError("strong author smoke request profile differs")
    if (
        metadata.get("endpoint_mode") != "local_client"
        or metadata.get("client_request_path") != "ollama_client_raw_request"
        or metadata.get("requested_model") != "glm-5.2:cloud"
        or metadata.get("provider_model") != "glm-5.2"
        or not str(metadata.get("thinking", "")).strip()
        or metadata.get("content") != raw
    ):
        raise ValueError("strong author smoke provider telemetry differs")
    result = {
        "schema": "pokechamp-strong-author-smoke-v1",
        "status": "ready",
        "endpoint_mode": "local_client",
        "client_request_path": metadata["client_request_path"],
        "local_client_url": "http://127.0.0.1:11434",
        "direct_ollama_api": False,
        "requested_model": metadata["requested_model"],
        "provider_model": metadata["provider_model"],
        "request_identity": request,
        "request_timeout_seconds": runtime.ollama_request_timeout_seconds,
        "thinking_present": True,
        "content_present": True,
        "response_record": str((response_root / "strong-author-smoke.json").resolve()),
    }
    summary_path = root.resolve() / "author-smoke" / "complete.json"
    if summary_path.exists():
        if read_json(summary_path) != result:
            raise ValueError("immutable author smoke summary differs")
    else:
        atomic_write_json(summary_path, result, exclusive=True)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    runtime = _runtime(args)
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
                    "train_repeat_prefix": args.train_repeat_prefix,
                    "eval_pairings": args.eval_pairings,
                    "eval_manifest": (
                        str(args.eval_manifest.resolve())
                        if args.eval_manifest is not None
                        else None
                    ),
                    "eval_seeds": args.eval_seeds,
                    "live_battles": live_battles,
                    "transport": {
                        "endpoint_mode": "local_client",
                        "local_client_url": "http://127.0.0.1:11434",
                        "gameplay_model": runtime.player_backend,
                        "gameplay_num_ctx": runtime.player_num_ctx,
                        "gameplay_num_predict": runtime.player_max_tokens,
                        "author_model": runtime.author_backend,
                        "author_thinking": runtime.author_thinking,
                        "author_num_ctx": runtime.author_num_ctx,
                        "author_num_predict": runtime.author_max_tokens,
                        "request_timeout_seconds": (
                            runtime.ollama_request_timeout_seconds
                        ),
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
        author_smoke = _run_author_smoke(args.root, runtime)
        if args.author_smoke_only:
            print(
                json.dumps(
                    author_smoke,
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
            return 0
        controller = ForcedEvolutionDiagnostic(
            ForcedDiagnosticConfig(
                project_root=PROJECT_ROOT,
                root=args.root,
                source_snapshot_root=args.source_snapshot_root,
                p0_hash=args.p0_hash,
                train_manifest=args.train_manifest,
                eval_manifest=args.eval_manifest,
                authoring_protected_ledger=args.authoring_protected_ledger,
                runtime=runtime,
                train_battles=args.train_battles,
                train_repeat_prefix=args.train_repeat_prefix,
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
