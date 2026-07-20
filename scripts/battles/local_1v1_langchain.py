"""
LangChain/LangGraph battle script for PokéChamp.

This is the entry point for battles using the new LangGraph agent
workflows.  It mirrors the existing ``local_1v1.py`` but uses
``LangChainPlayer`` for the player side.

**The original ``local_1v1.py`` is not modified.**

Usage::

    uv run python scripts/battles/local_1v1_langchain.py \\
        --player_prompt_algo react \\
        --player_backend gemini-2.5-flash \\
        --opponent_name abyssal

New prompt_algo choices:
    - ``react`` — ReAct agent with battle tool calling
    - ``io_langchain`` — Basic IO via LangGraph
    - ``cot_langchain`` — Chain-of-thought via LangGraph

All existing prompt_algo choices (io, sc, cot, tot, minimax, etc.)
also work — they fall through to the original LLMPlayer code.
"""

import asyncio
from tqdm import tqdm
import os
import sys
import argparse
import time
import json
import tempfile
import hashlib
from datetime import datetime, timezone

# Add the project root to Python path
project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
sys.path.insert(0, project_root)

from pathlib import Path

# §8: git 상태 메타 수집 헬퍼 (같은 디렉토리). 배틀 로그에 코드 상태 자동 기록.
from _experiment_meta import build_meta, dump_dirty_patch, REPO  # noqa: E402
from _experiment_observability import (  # noqa: E402
    fixed_team_integrity,
    terminal_outcome,
)

from common import *
from poke_env.ps_client.account_configuration import AccountConfiguration
from poke_env.player.team_util import (
    get_llm_player,
    get_metamon_teams,
    load_fixed_manifest,
    load_random_team,
)
from poke_env.data.replay_template import REPLAY_TEMPLATE
from pokechamp.ollama_cloud_gate import ollama_endpoint_mode  # noqa: E402

# LangChain-specific prompt algorithms
LANGCHAIN_PROMPT_ALGOS = ["react", "io_langchain", "cot_langchain"]
LLM_CALL_COUNT_SEMANTICS = "provider_attempts_v2"

# Extended prompt algo list: original + new
all_prompt_algos = prompt_algos + LANGCHAIN_PROMPT_ALGOS

parser = argparse.ArgumentParser(
    description="PokéChamp battle with LangChain/LangGraph agent support",
    allow_abbrev=False,
)

# Player arguments
parser.add_argument(
    "--player_prompt_algo",
    default="react",
    choices=all_prompt_algos,
    help="Prompt algorithm. 'react' uses ReAct agent with battle tools.",
)
parser.add_argument(
    "--player_backend",
    type=str,
    default="gemini-2.5-flash",
    help="LLM backend model name (any model supported by the project)",
)
parser.add_argument(
    "--player_name",
    type=str,
    default="pokechamp",
    help="Player bot name",
)
parser.add_argument("--player_device", type=int, default=0)

# Opponent arguments
parser.add_argument(
    "--opponent_prompt_algo",
    default="io",
    choices=prompt_algos,
    help="Opponent always uses the standard LLMPlayer; only standard algos allowed.",
)
parser.add_argument("--opponent_backend", type=str, default="gemini-2.5-pro")
parser.add_argument("--opponent_name", type=str, default="abyssal", choices=bot_choices)
parser.add_argument("--opponent_device", type=int, default=0)

# Shared arguments
parser.add_argument("--temperature", type=float, default=0.3)
parser.add_argument(
    "--max_tokens",
    type=int,
    default=8192,
    help="Max tokens for LLM generation (default: 8192)",
)
parser.add_argument(
    "--num_ctx",
    type=int,
    default=8192,
    help="Ollama context window in tokens (default: 8192)",
)
parser.add_argument(
    "--max_tool_calls",
    type=int,
    default=5,
    help="Max tool calls per turn for ReAct agent (default: 5)",
)
parser.add_argument(
    "--battle_format",
    default="gen9ou",
    choices=[
        "gen8randombattle",
        "gen8ou",
        "gen9ou",
        "gen9randombattle",
        "gen9vgc2025regi",
    ],
)
parser.add_argument("--log_dir", type=str, default="./battle_log/langchain")
parser.add_argument("--N", type=int, default=30)
parser.add_argument(
    "--seed", type=int, default=42, help="Random seed for reproducibility"
)
parser.add_argument("--player_api_key", type=str, default="")
parser.add_argument("--opponent_api_key", type=str, default="")

# Experiment flags
parser.add_argument("--enable_dynamic_flags", action="store_true", default=False)
parser.add_argument("--enable_dynamic_calcs", action="store_true", default=False)
parser.add_argument("--enable_showdown_oracle", action="store_true", default=False)
parser.add_argument(
    "--oracle_backend",
    choices=["damagecalc", "showdown", "compare"],
    default="damagecalc",
    help=(
        "damage backend used when --enable_showdown_oracle is on: "
        "damagecalc (default, @smogon/calc) | showdown (재현/compare용) | compare (both, log diff)"
    ),
)
parser.add_argument("--enable_llm_lead_selection", action="store_true", default=False)
parser.add_argument(
    "--critic_backend",
    type=str,
    default="",
    help=(
        "EXP-059 / EXP-060 feedback A2: second LLM that reviews the teampreview "
        "team_order / my_plan for internal consistency (generic — no hardcoded "
        "rules). Empty (default) = disabled. A stronger reviewer (e.g. "
        "gemini-2.5-pro) avoids sharing the lead model's blind spots. Now built "
        "as a separate LangChainBackend instance (was a model string no-op'd "
        "by get_LLM_action — the EXP-059 self-criticism trap)."
    ),
)
parser.add_argument(
    "--preview_backend",
    type=str,
    default="",
    help=(
        "EXP-060 feedback A1: backend used for the teampreview oneshot. Empty "
        "(default) = same model as --player_backend but with thinking ON "
        "(separate instance, isolated from the in-turn graph). Set to a "
        "different model to run teampreview on a stronger / cheaper model."
    ),
)
parser.add_argument(
    "--disable_plan_reconcile",
    action="store_true",
    default=False,
    help=(
        "EXP-060 feedback B2: disable the plan_reconcile node (route the tool "
        "loop straight to strategy_synthesis). Default OFF → reconcile ON. "
        "Used to ablate the lever (C1 = refactor only)."
    ),
)

# Team composition mode. "fixed" isolates matchups across ablations so a metric
# delta reflects the code change, not team composition noise (see
# docs/architecture/fixed-team-mode.md). Default "random" preserves the existing
# --seed baseline workflow unchanged.
parser.add_argument(
    "--team_mode",
    choices=["random", "fixed"],
    default="random",
    help="random (default, existing baseline) | fixed (manifest-driven deterministic teams)",
)
parser.add_argument(
    "--team_manifest",
    type=str,
    default=None,
    help="Path to fixed-team manifest JSON (required when --team_mode fixed)",
)

# Bounded-memory (L4/L5) context injection.  Gameplay never writes the
# episode/guide/skill store: ``shadow`` records retrieval telemetry without
# changing the prompt, while ``read_only`` injects the selected frozen layers.
parser.add_argument(
    "--memory_mode",
    choices=["off", "shadow", "read_only"],
    default="off",
    help=(
        "off (default, byte-identical) | shadow (telemetry only) | "
        "read_only (inject bounded-memory context)"
    ),
)
parser.add_argument(
    "--memory_store",
    type=str,
    default=None,
    help=(
        "Read-only store dir, or immutable snapshot-repository root when "
        "--memory_snapshot is supplied"
    ),
)
parser.add_argument(
    "--memory_layers",
    choices=["none", "l4", "l5", "both"],
    default="both",
    help="Frozen memory layers eligible for retrieval (default: both)",
)
parser.add_argument(
    "--memory_snapshot",
    type=str,
    default=None,
    help="Expected immutable snapshot hash under --memory_store (fail-closed)",
)
parser.add_argument(
    "--memory_experience_index",
    type=int,
    default=0,
    help="Stable lineage experience index used for deterministic recency",
)

# N=1 evolution-runner controls.  They are harmless in normal interactive
# runs and let the external orchestrator commit a terminal result before any
# post-battle authoring starts.
parser.add_argument(
    "--team_offset",
    type=int,
    default=0,
    help="Zero-based fixed-manifest row for the first battle",
)
parser.add_argument(
    "--assignment_id",
    type=str,
    default="",
    help="Immutable evolution assignment identifier recorded in result logs",
)
parser.add_argument(
    "--result_path",
    type=str,
    default=None,
    help="Atomically committed N=1 terminal result path for the orchestrator",
)
parser.add_argument(
    "--lifecycle_path",
    type=str,
    default=None,
    help=(
        "Durable N=1 lifecycle JSONL. A battle_started record prevents an "
        "unsafe retry after Showdown has created the battle."
    ),
)
parser.add_argument(
    "--block_result_path",
    type=str,
    default=None,
    help=(
        "Atomically committed aggregate result for one continuous N>1 "
        "reliability process"
    ),
)
parser.add_argument(
    "--block_lifecycle_path",
    type=str,
    default=None,
    help=(
        "Durable lifecycle JSONL for an N>1 reliability process. Once its "
        "first battle starts, the whole block is never transport-retried."
    ),
)

args = parser.parse_args()

if args.team_offset < 0:
    parser.error("--team_offset must be >= 0")
if args.memory_experience_index < 0:
    parser.error("--memory_experience_index must be non-negative")
if args.result_path and args.N != 1:
    parser.error("--result_path is only valid with --N 1")
if args.lifecycle_path and args.N != 1:
    parser.error("--lifecycle_path is only valid with --N 1")
if bool(args.result_path) != bool(args.lifecycle_path):
    parser.error("--result_path and --lifecycle_path must be supplied together")
if bool(args.block_result_path) != bool(args.block_lifecycle_path):
    parser.error(
        "--block_result_path and --block_lifecycle_path must be supplied together"
    )
if args.block_result_path and args.N <= 1:
    parser.error("--block_result_path is only valid with --N greater than 1")
if args.block_result_path and args.result_path:
    parser.error("single-battle and block result contracts are mutually exclusive")
if args.result_path and not args.assignment_id.strip():
    parser.error("--assignment_id is required with --result_path")
if args.block_result_path and not args.assignment_id.strip():
    parser.error("--assignment_id is required with --block_result_path")
if args.result_path and args.team_mode != "fixed":
    parser.error("--result_path requires --team_mode fixed")
if args.block_result_path and args.team_mode != "fixed":
    parser.error("--block_result_path requires --team_mode fixed")
if args.result_path and not args.memory_snapshot:
    parser.error("--result_path requires an immutable --memory_snapshot")
if args.block_result_path and not args.memory_snapshot:
    parser.error("--block_result_path requires an immutable --memory_snapshot")
if args.memory_snapshot and not args.memory_store:
    parser.error("--memory_snapshot requires --memory_store SNAPSHOT_ROOT")
if args.memory_mode == "off" and args.memory_snapshot:
    parser.error("--memory_snapshot requires --memory_mode shadow or read_only")
if args.memory_mode != "off" and not args.memory_store:
    parser.error("--memory_mode shadow/read_only requires --memory_store")
if args.memory_mode != "off" and args.player_prompt_algo != "react":
    parser.error(
        "bounded memory is currently supported only by --player_prompt_algo react"
    )
# Damage backend selection (effective only when --enable_showdown_oracle is on).
# compare mode runs both backends, logs the diff, and returns the showdown result.
from pokechamp.oracle_backend import set_default_backend

set_default_backend(args.oracle_backend)

# Set random seed if provided
if args.seed is not None:
    import random
    import numpy as np

    random.seed(args.seed)
    np.random.seed(args.seed)
    print(f"Using random seed: {args.seed}")


def _append_jsonl_fsync(path: str, payload: dict) -> None:
    """Append one lifecycle record and make it durable before returning."""

    target = os.path.abspath(path)
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    encoded = (
        json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    descriptor = os.open(target, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        os.write(descriptor, encoded)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    directory = os.open(parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _install_battle_started_marker(players, path: str, assignment_id: str) -> None:
    """Mark the point at which Showdown has actually created the battle.

    The marker is installed on both clients because either side may receive the
    room-init message first. The shared guard makes the append idempotent in the
    single asyncio event loop.
    """

    state = {"written": False}
    for battle_player in players:
        original = battle_player._create_battle

        async def create_and_mark(split_message, _original=original):
            battle = await _original(split_message)
            if not state["written"]:
                _append_jsonl_fsync(
                    path,
                    {
                        "schema": "pokechamp-evolution-lifecycle-v1",
                        "event_type": "battle_started",
                        "assignment_id": assignment_id,
                        "battle_tag": str(getattr(battle, "battle_tag", "") or ""),
                        "recorded_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
                state["written"] = True
            return battle

        battle_player._create_battle = create_and_mark


def save_battle_replay(battle, log_dir: str) -> bool:
    """Explicitly save HTML replay for a battle.

    This is a safety net for when ``AbstractBattle._finish_battle()`` did not
    write the replay HTML file — most likely because the synchronous LangGraph
    ``graph.invoke()`` call blocked the event-loop so the replay-saving step
    inside ``_finish_battle()`` did not run. The win/loss result itself is
    still recorded normally via the ``|win|``/``|tie|`` message handler.

    Returns True if a replay was saved (newly created), False otherwise.
    """
    if not log_dir or not battle:
        return False

    folder = log_dir
    filename = f"{battle._player_username} - {battle.battle_tag}.html"
    filepath = os.path.join(folder, filename)

    # Already saved by _finish_battle() — skip
    if os.path.exists(filepath):
        return False

    os.makedirs(folder, exist_ok=True)

    try:
        formatted_replay = REPLAY_TEMPLATE
        formatted_replay = formatted_replay.replace(
            "{BATTLE_TAG}", f"{battle.battle_tag}"
        )
        formatted_replay = formatted_replay.replace(
            "{PLAYER_USERNAME}", f"{battle._player_username}"
        )
        formatted_replay = formatted_replay.replace(
            "{OPPONENT_USERNAME}", f"{battle._opponent_username or 'Opponent'}"
        )
        replay_log = f">{battle.battle_tag}" + "\n".join(
            ["|".join(split_message) for split_message in battle._replay_data]
        )
        formatted_replay = formatted_replay.replace("{REPLAY_LOG}", replay_log)

        with open(filepath, "w", encoding="utf-8") as f:
            f.write(formatted_replay)
        return True
    except Exception as e:
        print(f"[WARN] Failed to save battle replay for {battle.battle_tag}: {e}")
        return False


def _atomic_write_json_fsync(path: str, payload: dict) -> None:
    """Durably publish JSON with an atomic rename.

    This is intentionally stricter than the best-effort decision telemetry:
    the evolution orchestrator treats this file as the result-first commit
    marker and must never observe a partially written terminal envelope.
    """

    parent = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".result-", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        try:
            dir_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            # The file itself is already fsynced and atomically visible.  Some
            # platforms/filesystems do not permit directory fsync.
            pass
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _source_contract_hash(*relative_paths: str) -> str:
    """Hash prompt/runtime source bytes in a stable path-labelled order."""

    digest = hashlib.sha256()
    for rel in sorted(relative_paths):
        path = os.path.join(project_root, rel)
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        with open(path, "rb") as fh:
            digest.update(fh.read())
        digest.update(b"\0")
    return digest.hexdigest()


def _file_descriptor(path: str) -> dict:
    """Describe a durable telemetry artifact without loading it all at once."""

    absolute = os.path.abspath(path)
    if not os.path.isfile(absolute):
        return {"path": absolute, "exists": False, "sha256": None, "bytes": 0}
    digest = hashlib.sha256()
    size = 0
    with open(absolute, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            size += len(chunk)
            digest.update(chunk)
    return {
        "path": absolute,
        "exists": True,
        "sha256": digest.hexdigest(),
        "bytes": size,
    }


def _get_langchain_player(
    args,
    backend: str,
    prompt_algo: str,
    name: str,
    KEY: str = "",
    battle_format: str = "gen9ou",
    llm_backend=None,
    device: int = 0,
    PNUMBER1: str = "",
    enable_dynamic_flags: bool = False,
    enable_dynamic_calcs: bool = False,
    enable_showdown_oracle: bool = False,
    enable_llm_lead_selection: bool = False,
    critic_backend: str = "",
    max_tool_calls: int = 5,
    memory_mode: str = "off",
    memory_store: str = None,
    memory_layers: str = "both",
    memory_snapshot: str = None,
    memory_experience_index: int = 0,
    preview_backend: str = "",
    enable_plan_reconcile: bool = True,
):
    """Create a LangChainPlayer for LangGraph-based algorithms."""
    from pokechamp.langchain_backend import LangChainBackend, normalize_model_spec
    from pokechamp.langchain_player import LangChainPlayer

    # Bounded-memory (L4/L5) service: None only for strict off mode.  Shadow
    # performs the same typed retrieval/telemetry but returns an empty prompt
    # block; read_only injects selected layers.  An explicit immutable
    # snapshot is verified before the first battle and never silently falls
    # back to off.
    memory_service = None
    memory_snapshot_hash = None
    memory_store_hash = None
    memory_schema_version = None
    memory_store_dir = None
    if memory_mode in ("shadow", "read_only"):
        from _experiment_meta import collect_git_state
        from pokechamp.memory import SCHEMA_VERSION, open_read_only_memory_service

        telemetry_dir = os.path.join(args.log_dir, "memory")
        read_store_dir = memory_store or telemetry_dir
        opened_snapshot_hash = None
        if memory_snapshot:
            from pokechamp.memory.evolution.snapshots import SnapshotRepository

            opened_snapshot = SnapshotRepository(memory_store).open(memory_snapshot)
            opened_snapshot_hash = opened_snapshot.snapshot_hash
            read_store_dir = str(
                getattr(opened_snapshot, "store_dir", None)
                or getattr(opened_snapshot, "path", None)
                or opened_snapshot
            )
        git_commit = collect_git_state(REPO).get("git_commit") or ""
        try:
            memory_service, memory_store_hash = open_read_only_memory_service(
                read_store_dir,
                telemetry_dir=telemetry_dir,
                git_commit=git_commit,
                experiment_id=f"langchain-{prompt_algo}",
                model=backend,
                prompt_algo=prompt_algo,
                source=(
                    "snapshot"
                    if memory_snapshot
                    else ("seed" if memory_store else "experiment")
                ),
                mode=memory_mode,
                layers=memory_layers,
                experience_index=memory_experience_index,
                strict_schema=True,
            )
            memory_snapshot_hash = opened_snapshot_hash or memory_store_hash
            memory_store_dir = read_store_dir
            memory_schema_version = SCHEMA_VERSION
        except Exception as e:
            raise SystemExit(
                "memory service init failed for an explicit shadow/read_only "
                f"arm; refusing silent off-mode fallback: {e}"
            ) from e

    server_config = None
    # Port isolation (infra, not an experiment variable): when SHOWDOWN_PORT is
    # set, connect to a Showdown instance on that port instead of the default
    # 8000 — used to run an experiment on a second server (e.g. alongside
    # another running experiment) without contention.
    _showdown_port = os.environ.get("SHOWDOWN_PORT")
    if _showdown_port:
        from poke_env.ps_client.server_configuration import ServerConfiguration

        server_config = ServerConfiguration(
            f"localhost:{_showdown_port}",
            "https://play.pokemonshowdown.com/action.php?",
        )
        # Opponent path: get_llm_player (online=False) passes
        # server_configuration=None, so LLMPlayer falls back to
        # LocalhostServerConfiguration (player.py:119). Patch the module
        # global so BOTH player (explicit server_config) and opponent
        # (fallback) land on the isolated port.
        import poke_env.player.player as _player_mod

        _player_mod.LocalhostServerConfiguration = server_config
    USERNAME = name
    PASSWORD = ""

    # Create LangChainBackend (in-turn graph, think=False)
    model_spec = normalize_model_spec(backend)
    lc_backend = LangChainBackend(
        model_spec,
        temperature=args.temperature,
        max_tokens=args.max_tokens,
        num_ctx=args.num_ctx,
    )

    # EXP-060 feedback A2: critic as a SEPARATE LangChainBackend instance.
    # Was a model string that get_LLM_action silently ignored (EXP-059 trap),
    # so the critic always ran on the player's own model.
    critic_obj = None
    if critic_backend:
        critic_obj = LangChainBackend(
            normalize_model_spec(critic_backend),
            temperature=args.temperature,
            max_tokens=1024,
        )

    # EXP-060 feedback A1: preview backend spec. Empty → the player builds a
    # think=True clone of the player backend internally (EXP-060 default).
    preview_spec = normalize_model_spec(preview_backend) if preview_backend else None

    player = LangChainPlayer(
        battle_format=battle_format,
        api_key=KEY,
        backend=backend,
        temperature=args.temperature,
        prompt_algo=prompt_algo,
        log_dir=args.log_dir,
        account_configuration=AccountConfiguration(f"{USERNAME}{PNUMBER1}", PASSWORD),
        server_configuration=server_config,
        save_replays=args.log_dir,
        device=device,
        llm_backend=lc_backend,
        enable_dynamic_flags=enable_dynamic_flags,
        enable_dynamic_calcs=enable_dynamic_calcs,
        enable_showdown_oracle=enable_showdown_oracle,
        enable_llm_lead_selection=enable_llm_lead_selection,
        critic_backend=critic_obj,
        preview_backend=preview_spec,
        max_tokens=args.max_tokens,
        max_tool_calls=max_tool_calls,
        memory_service=memory_service,
        enable_plan_reconcile=enable_plan_reconcile,
    )
    player._memory_snapshot_hash = memory_snapshot_hash
    player._memory_store_hash = memory_store_hash
    player._memory_store_dir = memory_store_dir
    player._memory_schema_version = memory_schema_version
    player._memory_layers = memory_layers if memory_mode != "off" else "none"
    player._memory_mode = memory_mode
    return player


async def main():
    _showdown_port = os.environ.get("SHOWDOWN_PORT")
    try:
        effective_showdown_port = int(_showdown_port or "8000")
    except ValueError as exc:
        raise SystemExit("SHOWDOWN_PORT must be an integer") from exc
    llm_endpoint_mode = ollama_endpoint_mode()

    print(f"\n{'='*50}")
    print("LANGCHAIN BATTLE")
    print(f"{'='*50}")
    print(f"Player: {args.player_name} ({args.player_backend})")
    print(f"  Algorithm: {args.player_prompt_algo}")
    if args.player_prompt_algo == "react":
        print(f"  Max Tool Calls: {args.max_tool_calls}")
    print(f"Opponent: {args.opponent_name} ({args.opponent_backend})")
    print(f"  Algorithm: {args.opponent_prompt_algo}")
    print(f"Format: {args.battle_format}")
    print(f"Battles: {args.N}")
    print(f"{'='*50}\n")

    # Create player — use LangChainPlayer for new algos, regular for old
    if args.player_prompt_algo in LANGCHAIN_PROMPT_ALGOS:
        player = _get_langchain_player(
            args,
            args.player_backend,
            args.player_prompt_algo,
            args.player_name,
            KEY=args.player_api_key,
            device=args.player_device,
            PNUMBER1=PNUMBER1,
            battle_format=args.battle_format,
            enable_dynamic_flags=args.enable_dynamic_flags,
            enable_dynamic_calcs=args.enable_dynamic_calcs,
            enable_showdown_oracle=args.enable_showdown_oracle,
            enable_llm_lead_selection=args.enable_llm_lead_selection,
            critic_backend=args.critic_backend,
            max_tool_calls=args.max_tool_calls,
            memory_mode=args.memory_mode,
            memory_store=args.memory_store,
            memory_layers=args.memory_layers,
            memory_snapshot=args.memory_snapshot,
            memory_experience_index=args.memory_experience_index,
            preview_backend=args.preview_backend,
            enable_plan_reconcile=(not args.disable_plan_reconcile),
        )
    else:
        player = get_llm_player(
            args,
            args.player_backend,
            args.player_prompt_algo,
            args.player_name,
            KEY=args.player_api_key,
            device=args.player_device,
            PNUMBER1=PNUMBER1,
            battle_format=args.battle_format,
            enable_dynamic_flags=args.enable_dynamic_flags,
            enable_dynamic_calcs=args.enable_dynamic_calcs,
            enable_showdown_oracle=args.enable_showdown_oracle,
            enable_llm_lead_selection=args.enable_llm_lead_selection,
        )

    # Create opponent (always uses standard player)
    opponent = get_llm_player(
        args,
        args.opponent_backend,
        args.opponent_prompt_algo,
        args.opponent_name,
        KEY=args.opponent_api_key,
        device=args.opponent_device,
        PNUMBER1=PNUMBER1 + "2",
        battle_format=args.battle_format,
    )

    lifecycle_path = args.lifecycle_path or args.block_lifecycle_path
    if lifecycle_path:
        _install_battle_started_marker(
            (player, opponent), lifecycle_path, args.assignment_id
        )

    # Load teams
    player_teamloader = None
    opponent_teamloader = None
    fixed_combo = None  # Fixed-team mode: deterministic matchups (experiment isolation)

    if args.team_mode == "fixed":
        if not args.team_manifest:
            raise SystemExit("--team_mode fixed requires --team_manifest PATH")
        fixed_combo = load_fixed_manifest(args.team_manifest)
        manifest_format = fixed_combo.manifest_meta.get("battle_format")
        if manifest_format != args.battle_format:
            raise SystemExit(
                "fixed manifest battle_format mismatch: "
                f"{manifest_format!r} != {args.battle_format!r}"
            )
        if fixed_combo.manifest_meta.get("immutable"):
            manifest_n = int(fixed_combo.manifest_meta.get("n_battles", 0))
            if args.team_offset + args.N > manifest_n:
                raise SystemExit(
                    "immutable v3 manifest range exceeded: "
                    f"offset={args.team_offset}, N={args.N}, rows={manifest_n}"
                )
        print(
            f"Fixed-team mode: manifest={args.team_manifest} "
            f"hash={fixed_combo.manifest_hash[:24]}..."
        )
    else:
        try:
            player_teamloader = get_metamon_teams(args.battle_format, "competitive")
            opponent_teamloader = get_metamon_teams(
                args.battle_format, "modern_replays"
            )
        except (ValueError, Exception) as e:
            print(f"Metamon teams not available: {e}")
            print("Falling back to static teams...")

    if "random" not in args.battle_format:
        if fixed_combo is not None:
            player.update_team(fixed_combo.player_at(args.team_offset))
            opponent.update_team(fixed_combo.opponent_at(args.team_offset))
            if hasattr(player, "set_own_pack"):
                player.set_own_pack(fixed_combo.player_sets_at(args.team_offset))
        elif player_teamloader is None or opponent_teamloader is None:
            player.update_team(load_random_team(id=None, vgc=False))
            opponent.update_team(load_random_team(id=None, vgc=False))
        else:
            player.set_teamloader(player_teamloader)
            opponent.set_teamloader(opponent_teamloader)
            player.update_team(player_teamloader.yield_team())
            opponent.update_team(opponent_teamloader.yield_team())

    # Run battles
    N = args.N
    battle_metrics = []

    pbar = tqdm(total=N)
    for i in range(N):
        battle_position = args.team_offset + i
        # Snapshot counters before battle
        prompt_tokens_before = (
            getattr(player.llm, "prompt_tokens", 0) if hasattr(player, "llm") else 0
        )
        completion_tokens_before = (
            getattr(player.llm, "completion_tokens", 0) if hasattr(player, "llm") else 0
        )
        player_rejections_before = int(getattr(player, "_team_rejection_count", 0))
        opponent_rejections_before = int(getattr(opponent, "_team_rejection_count", 0))
        expected_player_team = (
            fixed_combo.player_at(battle_position) if fixed_combo else ""
        )
        expected_opponent_team = (
            fixed_combo.opponent_at(battle_position) if fixed_combo else ""
        )

        t_start = time.time()

        x = np.random.randint(0, 100)
        if x > 50:
            initiator = "player"
            await player.battle_against(opponent, n_battles=1)
        else:
            initiator = "opponent"
            await opponent.battle_against(player, n_battles=1)

        elapsed = time.time() - t_start

        # Collect metrics
        prompt_tokens_after = (
            getattr(player.llm, "prompt_tokens", 0) if hasattr(player, "llm") else 0
        )
        completion_tokens_after = (
            getattr(player.llm, "completion_tokens", 0) if hasattr(player, "llm") else 0
        )

        # 직전 종료 배틀 = player.battles 에 가장 최근 추가된 것
        # (Python dict 는 삽입순을 보존하므로 list[-1] 이 직전 배틀).
        # 이전 코드는 max-turn 배틀을 재사용(reuse)해 won/turns 가 단일
        # 배틀 값으로 고정되는 버그(running-max reuse)가 있었다 — EXP-034 발견.
        battles_list = list(player.battles.values())
        latest_battle = battles_list[-1] if battles_list else None

        outcome = terminal_outcome(latest_battle)
        won = 1 if outcome == "win" else 0
        turns = latest_battle.turn if latest_battle else 0
        player_rejections = int(getattr(player, "_team_rejection_count", 0)) - (
            player_rejections_before
        )
        opponent_rejections = (
            int(getattr(opponent, "_team_rejection_count", 0))
            - opponent_rejections_before
        )
        team_integrity = (
            fixed_team_integrity(
                player,
                opponent,
                expected_player_team,
                expected_opponent_team,
                player_rejections=player_rejections,
                opponent_rejections=opponent_rejections,
            )
            if fixed_combo is not None
            else {}
        )
        battle_tag = str(getattr(latest_battle, "battle_tag", "") or "")
        preview_status = (
            player.preview_status_for_battle(battle_tag)
            if hasattr(player, "preview_status_for_battle")
            else "not_available"
        )
        preview_retry = (
            player.preview_retry_for_battle(battle_tag)
            if hasattr(player, "preview_retry_for_battle")
            else {}
        )
        preview_attempt_usage = preview_retry.get("attempt_usage", []) or []
        preview_prompt_tokens = sum(
            int(attempt.get("prompt_tokens", 0))
            for attempt in preview_attempt_usage
            if isinstance(attempt, dict)
            and isinstance(attempt.get("prompt_tokens"), int)
            and not isinstance(attempt.get("prompt_tokens"), bool)
        )
        preview_completion_tokens = sum(
            int(attempt.get("completion_tokens", 0))
            for attempt in preview_attempt_usage
            if isinstance(attempt, dict)
            and isinstance(attempt.get("completion_tokens"), int)
            and not isinstance(attempt.get("completion_tokens"), bool)
        )
        preview_usage_complete = len(preview_attempt_usage) == preview_retry.get(
            "attempt_count", 0
        ) and all(
            isinstance(attempt, dict)
            and isinstance(attempt.get("prompt_tokens"), int)
            and not isinstance(attempt.get("prompt_tokens"), bool)
            and attempt["prompt_tokens"] >= 0
            and isinstance(attempt.get("completion_tokens"), int)
            and not isinstance(attempt.get("completion_tokens"), bool)
            and attempt["completion_tokens"] >= 0
            for attempt in preview_attempt_usage
        )

        # A frozen evaluation arm must read one store for the whole battle.
        # Recompute after the battle and retain both hashes in the durable
        # result; a mismatch is a failed block, never a silent replacement.
        memory_store_hash_start = getattr(player, "_memory_store_hash", None)
        memory_store_hash_end = memory_store_hash_start
        memory_store_mutated = False
        memory_store_verification_error = None
        memory_service = getattr(player, "_memory_service", None)
        if memory_service is not None and hasattr(
            memory_service, "verify_store_unchanged"
        ):
            try:
                unchanged = memory_service.verify_store_unchanged()
                memory_store_hash_end = getattr(
                    memory_service, "store_hash_end", memory_store_hash_start
                )
                memory_store_mutated = (unchanged is False) or (
                    bool(memory_store_hash_start)
                    and memory_store_hash_end != memory_store_hash_start
                )
            except Exception as exc:
                memory_store_mutated = True
                memory_store_verification_error = str(exc)
        if args.memory_snapshot:
            try:
                from pokechamp.memory.evolution.snapshots import SnapshotRepository

                reopened = SnapshotRepository(args.memory_store).open(
                    args.memory_snapshot
                )
                if reopened.snapshot_hash != getattr(
                    player, "_memory_snapshot_hash", None
                ):
                    raise RuntimeError("snapshot identity changed during battle")
            except Exception as exc:
                memory_store_mutated = True
                memory_store_verification_error = str(exc)

        own_survivors = 0
        opponent_survivors = 0
        if latest_battle is not None:
            own_survivors = sum(
                not bool(getattr(mon, "fainted", False))
                for mon in (getattr(latest_battle, "team", None) or {}).values()
            )
            opponent_survivors = sum(
                not bool(getattr(mon, "fainted", False))
                for mon in (
                    getattr(latest_battle, "opponent_team", None) or {}
                ).values()
            )

        # Explicitly save HTML replay as a safety net.  The replay-write step
        # inside ``AbstractBattle._finish_battle`` may be skipped when the
        # synchronous LangGraph agent blocks the event-loop.
        for tag, b in player.battles.items():
            if not getattr(b, "_finished", False):
                save_battle_replay(b, args.log_dir)
            else:
                # Even if _finished is True, verify the file exists
                expected = os.path.join(
                    args.log_dir,
                    f"{b._player_username} - {b.battle_tag}.html",
                )
                if not os.path.exists(expected):
                    save_battle_replay(b, args.log_dir)

        battle_metrics.append(
            {
                "battle_index": i,
                "battle_tag": battle_tag,
                "outcome": outcome,
                "tied": outcome == "tie",
                "finished": bool(
                    latest_battle and getattr(latest_battle, "finished", False)
                ),
                "initiator": initiator,
                "won": won,
                "turns": turns,
                "own_survivors": own_survivors,
                "opponent_survivors": opponent_survivors,
                "survivor_difference": own_survivors - opponent_survivors,
                "prompt_tokens": prompt_tokens_after - prompt_tokens_before,
                "completion_tokens": completion_tokens_after - completion_tokens_before,
                "in_turn_prompt_tokens": int(
                    getattr(player, "in_turn_prompt_tokens", 0)
                ),
                "in_turn_completion_tokens": int(
                    getattr(player, "in_turn_completion_tokens", 0)
                ),
                "preview_prompt_tokens": preview_prompt_tokens,
                "preview_completion_tokens": preview_completion_tokens,
                "preview_usage_complete": preview_usage_complete,
                "token_accounting_verified": (
                    preview_usage_complete
                    and prompt_tokens_after - prompt_tokens_before
                    == int(getattr(player, "in_turn_prompt_tokens", 0))
                    + preview_prompt_tokens
                    and completion_tokens_after - completion_tokens_before
                    == int(getattr(player, "in_turn_completion_tokens", 0))
                    + preview_completion_tokens
                ),
                "llm_calls": getattr(player, "llm_call_count", 0),
                "in_turn_graph_calls": getattr(player, "llm_call_count", 0),
                "llm_call_count_semantics": LLM_CALL_COUNT_SEMANTICS,
                "json_parse_failures": getattr(player, "json_parse_failures", 0),
                "action_fallbacks": getattr(player, "action_fallbacks", 0),
                "graph_invocation_errors": getattr(
                    player, "graph_invocation_errors", 0
                ),
                "memory_retrieval_attempts": getattr(
                    player, "memory_retrieval_attempts", 0
                ),
                "memory_retrieval_errors": getattr(
                    player, "memory_retrieval_errors", 0
                ),
                "memory_telemetry_errors": getattr(
                    player, "memory_telemetry_errors", 0
                ),
                "elapsed_seconds": elapsed,
                "player_team_idx": (
                    fixed_combo.player_index(battle_position)
                    if fixed_combo is not None
                    else None
                ),
                "opponent_team_idx": (
                    fixed_combo.opponent_index(battle_position)
                    if fixed_combo is not None
                    else None
                ),
                "memory": getattr(player, "last_battle_memory_telemetry", {}),
                "memory_snapshot_hash": getattr(player, "_memory_snapshot_hash", None),
                "memory_store_hash_start": memory_store_hash_start,
                "memory_store_hash_end": memory_store_hash_end,
                "memory_store_mutated": memory_store_mutated,
                "memory_store_verification_error": (memory_store_verification_error),
                "preview_status": preview_status,
                "preview_retry": preview_retry,
                **team_integrity,
            }
        )

        terminal_telemetry_recorded = None
        if (
            memory_service is not None
            and latest_battle is not None
            and hasattr(memory_service, "record_terminal")
        ):
            terminal_telemetry_recorded = memory_service.record_terminal(
                latest_battle,
                {
                    "outcome": outcome,
                    "won": outcome == "win",
                    "tied": outcome == "tie",
                    "turns": turns,
                    "terminal_reason": outcome,
                    "battle_format": args.battle_format,
                    "surviving_pokemon": own_survivors,
                    "opponent_surviving_pokemon": opponent_survivors,
                    "decision_index": getattr(player, "llm_call_count", 0),
                },
            )
            if terminal_telemetry_recorded is False:
                player.memory_telemetry_errors = (
                    getattr(player, "memory_telemetry_errors", 0) + 1
                )
                battle_metrics[-1][
                    "memory_telemetry_errors"
                ] = player.memory_telemetry_errors
        battle_metrics[-1]["terminal_telemetry_recorded"] = terminal_telemetry_recorded

        # Result-first durability boundary for the external evolution worker.
        # No authoring/update code is called from this gameplay process.
        if args.result_path:
            decisions_path = os.path.join(args.log_dir, "memory", "decisions.jsonl")
            terminal_path = os.path.join(args.log_dir, "memory", "terminal.jsonl")
            memory_provenance = getattr(memory_service, "provenance", None)
            result_provenance = (
                memory_provenance.to_dict() if memory_provenance is not None else {}
            )
            result_provenance.update(
                {
                    "model": args.player_backend,
                    "model_version": args.player_backend,
                    "temperature": args.temperature,
                    "prompt_algo": args.player_prompt_algo,
                    "prompt_hash": _source_contract_hash(
                        "pokechamp/agents/react_agent.py",
                        "pokechamp/agents/common.py",
                        "pokechamp/prompts.py",
                    ),
                }
            )
            result_envelope = {
                "schema": "pokechamp-evolution-battle-result-v1",
                "assignment_id": args.assignment_id,
                "committed_at": datetime.now(timezone.utc).isoformat(),
                "config": {
                    "algorithm": args.player_prompt_algo,
                    "backend": args.player_backend,
                    "player_name": args.player_name,
                    "opponent_name": args.opponent_name,
                    "temperature": args.temperature,
                    "max_tokens": args.max_tokens,
                    "num_ctx": args.num_ctx,
                    "max_tool_calls": args.max_tool_calls,
                    "enable_llm_lead_selection": args.enable_llm_lead_selection,
                    "preview_memory_enabled": (
                        args.memory_mode != "off" and args.enable_llm_lead_selection
                    ),
                    "battle_format": args.battle_format,
                    "showdown_endpoint": (
                        f"http://127.0.0.1:{effective_showdown_port}"
                    ),
                    "llm_endpoint_mode": llm_endpoint_mode,
                    "llm_call_count_semantics": LLM_CALL_COUNT_SEMANTICS,
                    "seed": args.seed,
                    "team_manifest": args.team_manifest,
                    "team_manifest_hash": (
                        fixed_combo.manifest_hash if fixed_combo is not None else None
                    ),
                    "team_offset": battle_position,
                    "memory_mode": args.memory_mode,
                    "memory_store": args.memory_store,
                    "memory_layers": (
                        "none" if args.memory_mode == "off" else args.memory_layers
                    ),
                    "memory_snapshot": args.memory_snapshot,
                    "memory_snapshot_hash": getattr(
                        player, "_memory_snapshot_hash", None
                    ),
                    "memory_store_hash_start": memory_store_hash_start,
                    "memory_experience_index": args.memory_experience_index,
                    "prompt_contract_hash": _source_contract_hash(
                        "pokechamp/agents/react_agent.py",
                        "pokechamp/agents/common.py",
                        "pokechamp/langchain_player.py",
                        "pokechamp/prompts.py",
                    ),
                },
                "provenance": result_provenance,
                "battle": battle_metrics[-1],
                "artifacts": {
                    "log_dir": os.path.abspath(args.log_dir),
                    "decisions_jsonl": _file_descriptor(decisions_path),
                    "terminal_jsonl": _file_descriptor(terminal_path),
                    "langgraph_llm_log": _file_descriptor(
                        os.path.join(args.log_dir, "langgraph_llm_log.jsonl")
                    ),
                    "langgraph_tool_log": _file_descriptor(
                        os.path.join(args.log_dir, "langgraph_tool_log.jsonl")
                    ),
                    "preview_llm_log": _file_descriptor(
                        os.path.join(args.log_dir, "preview_llm_log.jsonl")
                    ),
                },
            }
            _atomic_write_json_fsync(args.result_path, result_envelope)
            _append_jsonl_fsync(
                args.lifecycle_path,
                {
                    "schema": "pokechamp-evolution-lifecycle-v1",
                    "event_type": "result_committed",
                    "assignment_id": args.assignment_id,
                    "battle_tag": battle_tag,
                    "result_path": os.path.abspath(args.result_path),
                    "recorded_at": datetime.now(timezone.utc).isoformat(),
                },
            )

        if memory_store_mutated:
            raise RuntimeError(
                "frozen memory store changed during battle; durable result "
                f"was retained at {args.result_path or args.log_dir}"
            )

        if "random" not in args.battle_format and i + 1 < N:
            if fixed_combo is not None:
                # Fixed team: deterministic next-battle team (no global RNG use).
                # Battle 0 was staged before the loop; here we stage battle i+1.
                next_position = battle_position + 1
                player.update_team(fixed_combo.player_at(next_position))
                opponent.update_team(fixed_combo.opponent_at(next_position))
                if hasattr(player, "set_own_pack"):
                    player.set_own_pack(fixed_combo.player_sets_at(next_position))
            elif "vgc" in args.battle_format:
                player.update_team(load_random_team(id=None, vgc=True))
                opponent.update_team(load_random_team(id=None, vgc=True))
            elif player_teamloader is None or opponent_teamloader is None:
                player.update_team(load_random_team(id=None, vgc=False))
                opponent.update_team(load_random_team(id=None, vgc=False))
            else:
                player.update_team(player_teamloader.yield_team())
                opponent.update_team(opponent_teamloader.yield_team())

        pbar.set_description(f"{player.win_rate*100:.2f}%")
        pbar.update(1)

    # Print results
    n_battles = player.n_finished_battles
    wins = player.n_won_battles
    win_rate = wins / n_battles * 100 if n_battles > 0 else 0
    avg_turns = (
        sum(m["turns"] for m in battle_metrics) / n_battles if n_battles > 0 else 0
    )
    avg_prompt = (
        sum(m["prompt_tokens"] for m in battle_metrics) / n_battles
        if n_battles > 0
        else 0
    )
    avg_completion = (
        sum(m["completion_tokens"] for m in battle_metrics) / n_battles
        if n_battles > 0
        else 0
    )
    avg_calls = (
        sum(m["llm_calls"] for m in battle_metrics) / n_battles if n_battles > 0 else 0
    )
    total_parse_failures = sum(m["json_parse_failures"] for m in battle_metrics)
    total_action_fallbacks = sum(m["action_fallbacks"] for m in battle_metrics)
    total_graph_invocation_errors = sum(
        m["graph_invocation_errors"] for m in battle_metrics
    )
    total_memory_retrieval_attempts = sum(
        m["memory_retrieval_attempts"] for m in battle_metrics
    )
    total_memory_retrieval_errors = sum(
        m["memory_retrieval_errors"] for m in battle_metrics
    )
    total_memory_telemetry_errors = sum(
        m["memory_telemetry_errors"] for m in battle_metrics
    )
    ties = sum(m["outcome"] == "tie" for m in battle_metrics)
    unresolved = sum(m["outcome"] in ("missing", "unresolved") for m in battle_metrics)
    team_integrity_failures = sum(
        m.get("team_integrity_verified") is False
        for m in battle_metrics
        if fixed_combo is not None
    )
    total_team_rejections = sum(
        m.get("player_team_rejections", 0) + m.get("opponent_team_rejections", 0)
        for m in battle_metrics
    )
    preview_first_empty = sum(
        bool(m.get("preview_retry", {}).get("first_response_empty"))
        for m in battle_metrics
    )
    preview_retry_attempts = sum(
        int(m.get("preview_retry", {}).get("retry_count", 0) or 0)
        for m in battle_metrics
    )
    preview_retry_successes = sum(
        m.get("preview_retry", {}).get("retry_success") is True for m in battle_metrics
    )
    preview_retry_failures = sum(
        m.get("preview_retry", {}).get("retry_success") is False for m in battle_metrics
    )
    preview_retry_exhausted = sum(
        bool(m.get("preview_retry", {}).get("retry_exhausted")) for m in battle_metrics
    )
    preview_gate_timeouts = sum(
        bool(m.get("preview_retry", {}).get("cloud_gate_timed_out"))
        for m in battle_metrics
    )
    preview_gate_wait_seconds = sum(
        float(m.get("preview_retry", {}).get("cloud_gate_wait_seconds", 0) or 0)
        for m in battle_metrics
    )
    preview_gate_hold_seconds = sum(
        float(m.get("preview_retry", {}).get("cloud_gate_hold_seconds", 0) or 0)
        for m in battle_metrics
    )
    avg_elapsed = (
        sum(m["elapsed_seconds"] for m in battle_metrics) / n_battles
        if n_battles > 0
        else 0
    )

    # Memory telemetry aggregates across battles (frozen bounded memory).
    # Per-battle "memory" is {} in off mode, so off-mode aggregates are all 0.
    mem_battles = [m["memory"] for m in battle_metrics if m.get("memory")]
    mem_total_decisions = sum(mb.get("memory_decisions_total", 0) for mb in mem_battles)
    if mem_total_decisions > 0:

        def _wavg(key):
            return (
                sum(
                    mb.get(key, 0) * mb.get("memory_decisions_total", 0)
                    for mb in mem_battles
                )
                / mem_total_decisions
            )

        mem_avg_tokens = _wavg("memory_avg_tokens_per_decision")
        mem_l4_hit_rate = _wavg("memory_l4_hit_rate")
        mem_l5_hit_rate = _wavg("memory_l5_hit_rate")
        mem_avg_latency = _wavg("memory_avg_retrieval_latency_ms")
    else:
        mem_avg_tokens = 0.0
        mem_l4_hit_rate = 0.0
        mem_l5_hit_rate = 0.0
        mem_avg_latency = 0.0
    mem_failopen_total = sum(mb.get("memory_failopen_count", 0) for mb in mem_battles)

    summary_text = (
        f"{'='*50}\n"
        f"LANGCHAIN EXPERIMENT RESULTS ({n_battles} battles)\n"
        f"{'='*50}\n"
        f"Algorithm:             {args.player_prompt_algo}\n"
        f"Backend:               {args.player_backend}\n"
        f"Win Rate:              {win_rate:.1f}% ({wins}/{n_battles})\n"
        f"Avg Turns per Battle:  {avg_turns:.1f}\n"
        f"Avg LLM Calls/Battle:  {avg_calls:.1f}\n"
        f"JSON Parse Failures:   {total_parse_failures}\n"
        f"Preview Empty/Retry:   {preview_first_empty}/{preview_retry_attempts} "
        f"(nonempty {preview_retry_successes}, empty/error "
        f"{preview_retry_failures}, exhausted {preview_retry_exhausted})\n"
        f"Preview Cloud Gate:    wait {preview_gate_wait_seconds:.1f}s, "
        f"hold {preview_gate_hold_seconds:.1f}s, timeout {preview_gate_timeouts}\n"
        f"Avg Prompt Tokens:     {avg_prompt:.0f}\n"
        f"Avg Completion Tokens: {avg_completion:.0f}\n"
        f"Avg Time per Battle:   {avg_elapsed:.1f}s\n"
        f"Seed:                  {args.seed}\n"
        f"{'='*50}"
    )
    print(f"\n{summary_text}")

    # Save experiment results as JSON for agent analysis.
    # §8: log_dir/ts 를 먼저 확정한 뒤 더티 patch dump → meta 조립 → JSON 쓰기 순으로.
    # 실험은 보통 코드 수정 후 커밋 전(더티 트리)에 돌아, 변경 diff 를 patch 로 남긴다.
    log_dir = args.log_dir
    os.makedirs(log_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")

    dirty_patch_name = (
        f"experiment_{args.player_prompt_algo}_"
        f"{args.player_backend.replace('/', '_')}_{ts}_dirty.patch"
    )
    dumped = dump_dirty_patch(REPO, Path(log_dir) / dirty_patch_name)
    patch_file = dirty_patch_name if dumped else None

    experiment_log = {
        "result_schema_version": 2,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "script": "local_1v1_langchain",
        "config": {
            "algorithm": args.player_prompt_algo,
            "backend": args.player_backend,
            "player_name": args.player_name,
            "opponent_name": args.opponent_name,
            "opponent_backend": args.opponent_backend,
            "opponent_algorithm": args.opponent_prompt_algo,
            "battle_format": args.battle_format,
            "showdown_endpoint": f"http://127.0.0.1:{effective_showdown_port}",
            "llm_endpoint_mode": llm_endpoint_mode,
            "n_battles": args.N,
            "seed": args.seed,
            "temperature": args.temperature,
            "max_tokens": args.max_tokens,
            "num_ctx": args.num_ctx,
            "max_tool_calls": args.max_tool_calls,
            "enable_dynamic_flags": args.enable_dynamic_flags,
            "enable_dynamic_calcs": args.enable_dynamic_calcs,
            "enable_showdown_oracle": args.enable_showdown_oracle,
            "oracle_backend": args.oracle_backend,
            "enable_llm_lead_selection": args.enable_llm_lead_selection,
            "preview_memory_enabled": (
                args.memory_mode != "off" and args.enable_llm_lead_selection
            ),
            "critic_backend": args.critic_backend,
            "preview_backend": args.preview_backend,
            "plan_reconcile": (not args.disable_plan_reconcile),
            "team_mode": args.team_mode,
            "team_manifest": args.team_manifest,
            "team_manifest_hash": (
                fixed_combo.manifest_hash if fixed_combo is not None else None
            ),
            "teams": fixed_combo.describe() if fixed_combo is not None else None,
            "memory_mode": args.memory_mode,
            "memory_store": args.memory_store,
            "memory_layers": (
                "none" if args.memory_mode == "off" else args.memory_layers
            ),
            "memory_snapshot": args.memory_snapshot,
            "memory_experience_index": args.memory_experience_index,
            "memory_snapshot_hash": getattr(player, "_memory_snapshot_hash", None),
            "memory_store_hash": getattr(player, "_memory_store_hash", None),
            "memory_schema_version": getattr(player, "_memory_schema_version", None),
            "team_offset": args.team_offset,
            "assignment_id": args.assignment_id or None,
            "prompt_contract_hash": _source_contract_hash(
                "pokechamp/agents/react_agent.py",
                "pokechamp/agents/common.py",
                "pokechamp/langchain_player.py",
                "pokechamp/prompts.py",
            ),
            "llm_call_metric": "in_turn_graph_only_excludes_preview",
            "llm_call_count_semantics": LLM_CALL_COUNT_SEMANTICS,
        },
        "summary": {
            "win_rate": round(win_rate, 1),
            "wins": wins,
            "n_battles": n_battles,
            "ties": ties,
            "unresolved": unresolved,
            "avg_turns": round(avg_turns, 1),
            "avg_llm_calls": round(avg_calls, 1),
            "json_parse_failures": total_parse_failures,
            "action_fallbacks": total_action_fallbacks,
            "graph_invocation_errors": total_graph_invocation_errors,
            "avg_prompt_tokens": round(avg_prompt),
            "avg_completion_tokens": round(avg_completion),
            "total_prompt_tokens": sum(
                int(m.get("prompt_tokens", 0) or 0) for m in battle_metrics
            ),
            "total_completion_tokens": sum(
                int(m.get("completion_tokens", 0) or 0) for m in battle_metrics
            ),
            "total_in_turn_llm_calls": sum(
                int(m.get("llm_calls", 0) or 0) for m in battle_metrics
            ),
            "total_preview_llm_calls": sum(
                int((m.get("preview_retry") or {}).get("attempt_count", 0) or 0)
                for m in battle_metrics
            ),
            "total_llm_calls_including_preview": sum(
                int(m.get("llm_calls", 0) or 0)
                + int((m.get("preview_retry") or {}).get("attempt_count", 0) or 0)
                for m in battle_metrics
            ),
            "avg_time_per_battle_seconds": round(avg_elapsed, 1),
            "total_time_seconds": round(
                sum(m["elapsed_seconds"] for m in battle_metrics), 1
            ),
            "memory_decisions_total": mem_total_decisions,
            "memory_avg_tokens_per_decision": round(mem_avg_tokens, 2),
            "memory_l4_hit_rate": round(mem_l4_hit_rate, 3),
            "memory_l5_hit_rate": round(mem_l5_hit_rate, 3),
            "memory_failopen_count": mem_failopen_total,
            "memory_retrieval_attempts": total_memory_retrieval_attempts,
            "memory_retrieval_errors": total_memory_retrieval_errors,
            "memory_telemetry_errors": total_memory_telemetry_errors,
            "memory_avg_retrieval_latency_ms": round(mem_avg_latency, 3),
            "memory_store_mutations": sum(
                bool(m.get("memory_store_mutated")) for m in battle_metrics
            ),
            "team_integrity_failures": team_integrity_failures,
            "team_rejections": total_team_rejections,
            "preview_first_response_empty": preview_first_empty,
            "preview_retry_attempts": preview_retry_attempts,
            "preview_retry_successes": preview_retry_successes,
            "preview_retry_failures": preview_retry_failures,
            "preview_retry_exhausted": preview_retry_exhausted,
            "preview_cloud_gate_timeouts": preview_gate_timeouts,
            "preview_cloud_gate_wait_seconds": round(
                preview_gate_wait_seconds,
                3,
            ),
            "preview_cloud_gate_hold_seconds": round(
                preview_gate_hold_seconds,
                3,
            ),
        },
        "battles": battle_metrics,
        "meta": build_meta(REPO, patch_file),
    }

    if args.block_result_path:
        prompt_contract_hash = _source_contract_hash(
            "pokechamp/agents/react_agent.py",
            "pokechamp/agents/common.py",
            "pokechamp/langchain_player.py",
            "pokechamp/prompts.py",
        )
        block_result = {
            "schema": "pokechamp-reliability-block-result-v1",
            "assignment_id": args.assignment_id,
            "committed_at": datetime.now(timezone.utc).isoformat(),
            "config": dict(experiment_log["config"]),
            "summary": dict(experiment_log["summary"]),
            "battles": list(battle_metrics),
            "provenance": {
                "model": args.player_backend,
                "model_version": args.player_backend,
                "temperature": args.temperature,
                "prompt_algo": args.player_prompt_algo,
                "prompt_hash": prompt_contract_hash,
            },
            "artifacts": {
                "log_dir": os.path.abspath(args.log_dir),
                "decisions_jsonl": _file_descriptor(
                    os.path.join(args.log_dir, "memory", "decisions.jsonl")
                ),
                "terminal_jsonl": _file_descriptor(
                    os.path.join(args.log_dir, "memory", "terminal.jsonl")
                ),
                "langgraph_llm_log": _file_descriptor(
                    os.path.join(args.log_dir, "langgraph_llm_log.jsonl")
                ),
                "langgraph_tool_log": _file_descriptor(
                    os.path.join(args.log_dir, "langgraph_tool_log.jsonl")
                ),
                "preview_llm_log": _file_descriptor(
                    os.path.join(args.log_dir, "preview_llm_log.jsonl")
                ),
            },
        }
        _atomic_write_json_fsync(args.block_result_path, block_result)
        _append_jsonl_fsync(
            args.block_lifecycle_path,
            {
                "schema": "pokechamp-evolution-lifecycle-v1",
                "event_type": "result_committed",
                "assignment_id": args.assignment_id,
                "result_path": os.path.abspath(args.block_result_path),
                "recorded_at": datetime.now(timezone.utc).isoformat(),
            },
        )

    log_path = os.path.join(
        log_dir,
        f"experiment_{args.player_prompt_algo}_{args.player_backend.replace('/', '_')}_{ts}.json",
    )
    with open(log_path, "w", encoding="utf-8") as f:
        json.dump(experiment_log, f, indent=2, ensure_ascii=False)
    print(f"Experiment log saved to: {log_path}")
    if patch_file:
        print(f"Dirty code patch saved to: {os.path.join(log_dir, patch_file)}")


if __name__ == "__main__":
    asyncio.run(main())
