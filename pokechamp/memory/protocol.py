"""Fail-closed controller for the 326-battle AgenticSTS evolution pilot.

The battle process never authors memory.  This module executes the frozen
schedule in order, delegates TRAIN post-processing to ``EvolutionOrchestrator``,
and commits one normalized row per scheduled battle.  EXP-075's ten-battle
reliability stage is intentionally one continuous ``--N 10`` process even
though it hydrates ten rows in the 326-row analysis schedule.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.metadata
import json
import math
import os
import posixpath
import re
import shlex
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Protocol, Sequence

from .evaluation import (
    HARD_FAILURE_FIELDS,
    build_agenticsts_schedule,
    normalize_runner_result,
    validate_results_against_schedule,
    validate_schedule,
)
from .evolution.artifacts import (
    artifact_descriptor,
    atomic_write_bytes,
    atomic_write_json,
    canonical_json_bytes,
    fsync_directory,
    read_json,
    read_jsonl,
    sha256_bytes,
    sha256_file,
)
from .evolution.journal import DurableFileLock, EventJournal
from .evolution.models import Assignment, ProtectedSplitLedger, RunnerPaths
from .evolution.orchestrator import (
    EvolutionOrchestrator,
    FatalAssignmentError,
    PostrunExhaustedError,
)
from .evolution.runner import SubprocessBattleRunner
from .evolution.snapshots import Snapshot, SnapshotRepository
from .p0_audit import validate_p0_bundle
from pokechamp.ollama_cloud_gate import (
    DEFAULT_LOCK_PATH,
    DEFAULT_LOCK_TIMEOUT_SECONDS,
    DEFAULT_MAX_EMPTY_RETRIES,
    DEFAULT_REQUEST_TIMEOUT_SECONDS,
    DEFAULT_RETRY_BASE_DELAY_SECONDS,
    ollama_endpoint_mode,
)
from .splits import (
    DYNAMIC_V2_MANIFEST_NAME,
    DYNAMIC_V2_MANIFEST_SHA256,
    DYNAMIC_V2_PACKED_SET_SHA256,
    DYNAMIC_V2_PACKED_SHA256,
    DYNAMIC_V2_TEAM_COUNT,
    FREEZE_CONTRACT_FILES,
    SPLIT_COUNTS,
    build_authoring_protected_ledger,
    packed_hash_set_sha256,
    showdown_node_runtime_identity,
    showdown_runtime_files,
    showdown_runtime_sha256,
)


RELIABILITY_BLOCK_ID = "exp075-n10-continuous"
PROTOCOL_SCHEMA = "pokechamp-agenticsts-protocol-v1"
COMPLETION_SCHEMA = "pokechamp-agenticsts-job-completion-v1"
REGISTERED_PROCESS_ENVIRONMENT: dict[str, str | None] = {
    "POKECHAMP_OLLAMA_ENDPOINT_MODE": "local_client",
    "OLLAMA_API_KEY": None,
    "POKECHAMP_OLLAMA_CLOUD_LOCK_PATH": DEFAULT_LOCK_PATH,
    "POKECHAMP_OLLAMA_CLOUD_LOCK_TIMEOUT_SECONDS": str(DEFAULT_LOCK_TIMEOUT_SECONDS),
    "POKECHAMP_OLLAMA_CLOUD_REQUEST_TIMEOUT_SECONDS": str(
        DEFAULT_REQUEST_TIMEOUT_SECONDS
    ),
    "POKECHAMP_OLLAMA_CLOUD_MAX_EMPTY_RETRIES": str(DEFAULT_MAX_EMPTY_RETRIES),
    "POKECHAMP_OLLAMA_CLOUD_RETRY_BASE_DELAY_SECONDS": str(
        DEFAULT_RETRY_BASE_DELAY_SECONDS
    ),
    "PYTHONHASHSEED": "0",
    "PYTHONNOUSERSITE": "1",
    "PYTHONPATH": None,
}
_AUTHORING_COUNTERS = (
    "hidden_leak_count",
    "postrun_failures",
    "hard_harm_count",
    "protected_split_violations",
    "public_validation_failures",
    "mechanics_validation_failures",
)


def holdout_consumption_marker_path(holdout_manifest: Path | str) -> Path:
    """Return the cross-protocol tombstone for the frozen FINAL HOLDOUT."""

    manifest = Path(holdout_manifest).resolve()
    return manifest.parent / "final-holdout-consumed.json"


class ProtocolError(RuntimeError):
    """The frozen protocol cannot safely continue."""


class ProtocolIdentityError(ProtocolError):
    """A frozen input, runtime contract, or resume identity changed."""


class Gate0Error(ProtocolError):
    """The live EXP-075 reliability block failed."""


class JobExecutionError(ProtocolError):
    """A scheduled battle did not produce a usable durable result."""


def _mapping(path: Path) -> Mapping[str, Any]:
    value = read_json(path)
    if not isinstance(value, Mapping):
        raise ProtocolIdentityError(f"expected JSON object: {path}")
    return value


def _require_regular_file(path: Path, label: str) -> Path:
    resolved_parent = path.parent.resolve(strict=True)
    candidate = resolved_parent / path.name
    if not candidate.is_file() or candidate.is_symlink():
        raise ProtocolIdentityError(
            f"{label} must be a non-symlink regular file: {path}"
        )
    return candidate


def _normalise_hash(value: Any) -> str:
    if not isinstance(value, str):
        raise ProtocolIdentityError(f"SHA-256 digest must be a string: {value!r}")
    digest = value.removeprefix("sha256:")
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ProtocolIdentityError(f"invalid SHA-256 digest: {value!r}")
    return digest


def _source_contract_hash(project_root: Path, relative_paths: Sequence[str]) -> str:
    digest = hashlib.sha256()
    for relative in sorted(relative_paths):
        path = project_root / relative
        if not path.is_file() or path.is_symlink():
            raise ProtocolIdentityError(f"prompt/runtime contract file missing: {path}")
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _implementation_contract_files(project_root: Path) -> tuple[str, ...]:
    fixed = {
        "scripts/battles/local_1v1_langchain.py",
        "scripts/battles/_experiment_meta.py",
        "scripts/battles/_experiment_observability.py",
        "scripts/exp/analyze_agenticsts_evolution.py",
        "scripts/exp/run_agenticsts_evolution.py",
        "common.py",
        "pyproject.toml",
        "uv.lock",
    }
    for relative_root in ("bots", "pokechamp", "poke_env"):
        source_root = project_root / relative_root
        fixed.update(
            str(path.relative_to(project_root))
            for path in source_root.rglob("*.py")
            if path.is_file() and not path.is_symlink()
        )
    static_root = project_root / "poke_env/data/static"
    fixed.update(
        str(path.relative_to(project_root))
        for path in static_root.rglob("*")
        if path.is_file()
        and not path.is_symlink()
        and path.suffix.lower() in {".json", ".txt"}
    )
    return tuple(sorted(fixed))


def _python_environment_identity() -> tuple[dict[str, Any], list[str]]:
    """Deterministic interpreter and installed-distribution identity."""

    distributions: set[str] = set()
    for distribution in importlib.metadata.distributions():
        metadata = distribution.metadata
        name = metadata["Name"] if "Name" in metadata else None
        version = distribution.version
        if not name or not version:
            continue
        canonical_name = re.sub(r"[-_.]+", "-", str(name)).lower()
        distributions.add(f"{canonical_name}=={version}")
    runtime = {
        "executable": str(Path(sys.executable).resolve()),
        "implementation": sys.implementation.name,
        "version": list(sys.version_info[:5]),
        "cache_tag": sys.implementation.cache_tag,
    }
    return runtime, sorted(distributions)


def _validated_node_runtime(value: Any) -> dict[str, str]:
    expected_fields = {
        "node_executable",
        "node_version",
        "npm_executable",
        "npm_version",
        "package_json_sha256",
        "package_lock_sha256",
        "npm_dependency_tree_sha256",
    }
    if not isinstance(value, Mapping) or set(value) != expected_fields:
        raise ProtocolIdentityError("Node runtime identity contract differs")
    normalized = {str(key): str(item) for key, item in value.items()}
    for field in ("node_executable", "npm_executable"):
        if not Path(normalized[field]).is_absolute():
            raise ProtocolIdentityError("Node runtime executable is not absolute")
    if not normalized["node_version"] or not normalized["npm_version"]:
        raise ProtocolIdentityError("Node/npm version identity is missing")
    for field in (
        "package_json_sha256",
        "package_lock_sha256",
        "npm_dependency_tree_sha256",
    ):
        _normalise_hash(normalized[field])
    return normalized


def _git_commit(path: Path) -> str:
    completed = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _listening_pids(port: int) -> set[int]:
    """Resolve a Linux TCP listener to owning process IDs via ``/proc``."""

    inodes: set[str] = set()
    for table in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
        try:
            lines = table.read_text(encoding="ascii").splitlines()[1:]
        except OSError as exc:
            raise ProtocolIdentityError("cannot inspect Showdown listener") from exc
        for line in lines:
            fields = line.split()
            if len(fields) < 10:
                continue
            local = fields[1].rsplit(":", 1)
            if len(local) == 2 and int(local[1], 16) == port and fields[3] == "0A":
                inodes.add(fields[9])
    pids: set[int] = set()
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            for descriptor in (proc / "fd").iterdir():
                try:
                    target = os.readlink(descriptor)
                except OSError:
                    continue
                if target.startswith("socket:[") and target[8:-1] in inodes:
                    pids.add(int(proc.name))
                    break
        except OSError:
            continue
    return pids


def _showdown_server_identity(
    showdown_dir: Path, *, host: str, port: int
) -> dict[str, Any]:
    """Prove port 8000 is owned by this freshly-built vendored checkout."""

    try:
        with socket.create_connection((host, port), timeout=2.0):
            pass
    except OSError as exc:
        raise ProtocolIdentityError(
            "the pinned Showdown endpoint is unavailable"
        ) from exc
    root = showdown_dir.resolve(strict=True)
    candidates: list[tuple[int, list[str], Path, Path, int]] = []
    for pid in sorted(_listening_pids(port)):
        proc = Path("/proc") / str(pid)
        try:
            command = [
                value.decode("utf-8", "strict")
                for value in (proc / "cmdline").read_bytes().split(b"\0")
                if value
            ]
            cwd = (proc / "cwd").resolve(strict=True)
            executable = (proc / "exe").resolve(strict=True)
            process_environment = {}
            for raw_entry in (proc / "environ").read_bytes().split(b"\0"):
                if b"=" not in raw_entry:
                    continue
                raw_name, raw_value = raw_entry.split(b"=", 1)
                name = raw_name.decode("utf-8", "strict")
                if name in {"NODE_OPTIONS", "NODE_PATH"}:
                    process_environment[name] = raw_value.decode("utf-8", "strict")
            started_ns = proc.stat().st_ctime_ns
        except (OSError, UnicodeError):
            continue
        if (
            cwd == root
            and len(command) == 5
            and command[1:]
            == [
                "pokemon-showdown",
                "start",
                "--skip-build",
                "--no-security",
            ]
            and not process_environment.get("NODE_OPTIONS")
            and not process_environment.get("NODE_PATH")
        ):
            candidates.append((pid, command, cwd, executable, started_ns))
    if len(candidates) != 1:
        raise ProtocolIdentityError(
            "port 8000 is not owned by one pinned pokemon-showdown process"
        )
    pid, command, cwd, executable, started_ns = candidates[0]
    latest_runtime_mtime = max(
        path.stat().st_mtime_ns for path in showdown_runtime_files(root)
    )
    if latest_runtime_mtime > started_ns:
        raise ProtocolIdentityError(
            "Pokemon Showdown runtime changed after server start; rebuild/restart it"
        )
    return {
        "pid": pid,
        "cwd": str(cwd),
        "executable": str(executable),
        "node_environment": {"NODE_OPTIONS": None, "NODE_PATH": None},
        "command": command,
        "started_ns": started_ns,
        "endpoint": f"http://{host}:{port}",
    }


def _safe_component(value: str) -> str:
    safe = "".join(char if char.isalnum() or char in "-_" else "_" for char in value)
    if not safe:
        raise ProtocolIdentityError("empty path component")
    return safe


def _write_or_verify_json(path: Path, value: Mapping[str, Any]) -> None:
    expected = dict(value)
    if path.exists():
        if read_json(path) != expected:
            raise ProtocolIdentityError(f"immutable artifact conflict: {path}")
        return
    atomic_write_json(path, expected, exclusive=True)


def _write_or_verify_bytes(path: Path, raw: bytes) -> None:
    if path.exists():
        if path.read_bytes() != raw:
            raise ProtocolIdentityError(f"immutable artifact conflict: {path}")
        return
    atomic_write_bytes(path, raw, exclusive=True)


def _validate_v3_manifest_structure(
    manifest: Mapping[str, Any], split: str, battle_format: str
) -> None:
    """Apply the registered v3 loader schema before any live process starts."""

    allowed_top = {
        "version",
        "schema",
        "mode",
        "immutable",
        "battle_format",
        "split",
        "n_battles",
        "seed",
        "dataset",
        "player",
        "opponent",
        "description",
        "custom_purpose",
        "protected_ledger_sha256",
    }
    expected_count = SPLIT_COUNTS[split] * 5
    if (
        set(manifest) - allowed_top
        or manifest.get("version") != 3
        or manifest.get("schema") != "pokechamp-fixed-team-manifest-v3"
        or manifest.get("mode") != "fixed"
        or manifest.get("immutable") is not True
        or manifest.get("battle_format") != battle_format
        or manifest.get("split") != split
        or manifest.get("seed") != 20260714
        or manifest.get("n_battles") != expected_count
    ):
        raise ProtocolIdentityError(f"{split} v3 manifest contract differs")
    dataset = manifest.get("dataset")
    if not isinstance(dataset, Mapping) or set(dataset) != {
        "set",
        "revision",
        "pool_size",
        "pool_ledger_sha256",
    }:
        raise ProtocolIdentityError(f"{split} v3 dataset contract differs")

    team_fields = {
        "pool_index",
        "path",
        "file_sha256",
        "packed_sha256",
        "dynamic_score",
        "quintile",
    }
    side_hashes: dict[str, set[str]] = {}
    for role in ("player", "opponent"):
        side = manifest.get(role)
        if not isinstance(side, Mapping) or set(side) != {
            "set",
            "indices",
            "teams",
            "allocation",
        }:
            raise ProtocolIdentityError(f"{split} {role} v3 side contract differs")
        allocation = side.get("allocation")
        if not isinstance(allocation, Mapping) or dict(allocation) != {
            "role": role,
            "split": split,
            "per_quintile": SPLIT_COUNTS[split],
            "quintiles": [1, 2, 3, 4, 5],
            "order": "role_then_train_dev_holdout;seeded_shuffle",
        }:
            raise ProtocolIdentityError(f"{split} {role} allocation contract differs")
        indices = side.get("indices")
        teams = side.get("teams")
        if (
            side.get("set") != dataset.get("set")
            or not isinstance(indices, list)
            or not isinstance(teams, list)
            or len(indices) != expected_count
            or len(teams) != expected_count
        ):
            raise ProtocolIdentityError(f"{split} {role} team count differs")
        hashes: set[str] = set()
        quintiles: dict[int, int] = {value: 0 for value in range(1, 6)}
        for position, team in enumerate(teams):
            if not isinstance(team, Mapping) or set(team) != team_fields:
                raise ProtocolIdentityError(
                    f"{split} {role} team record contract differs"
                )
            index = team.get("pool_index")
            path = team.get("path")
            score = team.get("dynamic_score")
            quintile = team.get("quintile")
            if (
                not isinstance(index, int)
                or isinstance(index, bool)
                or index < 0
                or index != indices[position]
                or not isinstance(path, str)
                or not path
                or path.startswith("/")
                or "\\" in path
                or posixpath.normpath(path) != path
                or path == ".."
                or path.startswith("../")
                or not isinstance(score, (int, float))
                or isinstance(score, bool)
                or not math.isfinite(float(score))
                or isinstance(quintile, bool)
                or quintile not in quintiles
            ):
                raise ProtocolIdentityError(
                    f"{split} {role} team record value is invalid"
                )
            for field in ("file_sha256", "packed_sha256"):
                if len(_normalise_hash(team.get(field))) != 64:
                    raise ProtocolIdentityError(
                        f"{split} {role} team digest is invalid"
                    )
            packed = _normalise_hash(team.get("packed_sha256"))
            if packed in hashes:
                raise ProtocolIdentityError(f"{split} {role} repeats a team")
            hashes.add(packed)
            quintiles[int(quintile)] += 1
        if len(set(indices)) != expected_count or set(quintiles.values()) != {
            SPLIT_COUNTS[split]
        }:
            raise ProtocolIdentityError(
                f"{split} {role} quintile/index allocation differs"
            )
        side_hashes[role] = hashes
    if side_hashes["player"] & side_hashes["opponent"]:
        raise ProtocolIdentityError(f"{split} roles reuse a packed team")


@dataclass(frozen=True, slots=True)
class ProtocolManifests:
    train: Path
    dev: Path
    holdout: Path

    def path_for_phase(self, phase: str) -> Path:
        if phase in {"reliability", "train"}:
            return self.train
        if phase == "dev":
            return self.dev
        if phase == "holdout":
            return self.holdout
        raise ProtocolIdentityError(f"unknown phase: {phase}")

    def as_dict(self) -> dict[str, Path]:
        return {"train": self.train, "dev": self.dev, "holdout": self.holdout}


@dataclass(frozen=True, slots=True)
class ProtocolFrozenArtifacts:
    """Freeze-time evidence required before any live protocol process."""

    pool_ledger: Path
    showdown_legality: Path
    artifact_manifest: Path

    def as_dict(self) -> dict[str, Path]:
        return {
            "pool_ledger": self.pool_ledger,
            "showdown_legality": self.showdown_legality,
            "artifact_manifest": self.artifact_manifest,
        }


@dataclass(frozen=True, slots=True)
class ProtocolRuntimeConfig:
    """Frozen gameplay/authoring identity and subprocess settings."""

    runtime_profile: str = "registered_pilot"
    project_root: Path = Path(".")
    script: Path = Path("scripts/battles/local_1v1_langchain.py")
    python: str = sys.executable
    cwd: Path = Path(".")
    timeout_seconds: int = 4 * 60 * 60
    player_backend: str = "ollama/glm-5.1:cloud"
    player_model_version: str = "ollama/glm-5.1:cloud"
    player_name: str = "pokechamp"
    player_prompt_algo: str = "react"
    opponent_name: str = "abyssal"
    battle_format: str = "gen9ou"
    temperature: float = 0.3
    player_max_tokens: int = 8192
    player_num_ctx: int = 8192
    max_tool_calls: int = 5
    enable_llm_lead_selection: bool = True
    runner_args: tuple[str, ...] = ()
    prompt_contract_files: tuple[str, ...] = (
        "pokechamp/agents/react_agent.py",
        "pokechamp/agents/common.py",
        "pokechamp/langchain_player.py",
        "pokechamp/prompts.py",
    )
    showdown_dir: Path = Path("pokemon-showdown")
    showdown_host: str = "127.0.0.1"
    showdown_port: int = 8000
    author_backend: str = "ollama/glm-5.1:cloud"
    author_model_version: str = "ollama/glm-5.1:cloud"
    author_temperature: float = 0.3
    author_prompt_hash: str = ""
    author_max_tokens: int = 4096
    author_num_ctx: int = 8192
    author_thinking: bool | Literal["low", "medium", "high", "max"] = False
    ollama_request_timeout_seconds: int = 600

    def __post_init__(self) -> None:
        project_root = self.project_root.resolve()
        expected_script = (
            project_root / "scripts" / "battles" / "local_1v1_langchain.py"
        )
        if self.cwd.resolve() != project_root:
            raise ValueError("protocol cwd must equal the frozen project root")
        if Path(self.python).resolve() != Path(sys.executable).resolve():
            raise ValueError("protocol Python must equal the controller interpreter")
        if (
            self.script.resolve() != expected_script.resolve()
            or not expected_script.is_file()
            or expected_script.is_symlink()
        ):
            raise ValueError("protocol script must be the frozen repository runner")
        if self.timeout_seconds != 4 * 60 * 60:
            raise ValueError("registered pilot timeout_seconds must be 14400")
        if self.showdown_host != "127.0.0.1" or self.showdown_port != 8000:
            raise ValueError("registered pilot requires Showdown at 127.0.0.1:8000")
        if self.runtime_profile not in {
            "registered_pilot",
            "forced_diagnostic_v2",
        }:
            raise ValueError(f"unsupported runtime profile: {self.runtime_profile}")
        if self.player_backend != "ollama/glm-5.1:cloud" or (
            self.player_model_version != "ollama/glm-5.1:cloud"
        ):
            raise ValueError(
                "memory experiments require exact ollama/glm-5.1:cloud gameplay"
            )
        if self.runtime_profile == "registered_pilot":
            if (
                self.author_backend != "ollama/glm-5.1:cloud"
                or self.author_model_version != "ollama/glm-5.1:cloud"
            ):
                raise ValueError(
                    "registered pilot requires exact ollama/glm-5.1:cloud model specs"
                )
            if (
                self.author_max_tokens != 4096
                or self.author_num_ctx != 8192
                or self.author_thinking is not False
                or self.ollama_request_timeout_seconds != 600
            ):
                raise ValueError("registered pilot author generation settings differ")
        else:
            if (
                self.author_backend != "ollama/glm-5.2:cloud"
                or self.author_model_version != "ollama/glm-5.2:cloud"
                or self.author_max_tokens != 131_072
                or self.author_num_ctx != 1_000_000
                or self.author_thinking != "max"
                or self.ollama_request_timeout_seconds != 3600
            ):
                raise ValueError(
                    "forced diagnostic requires glm-5.2:cloud, think=max, "
                    "num_ctx=1000000, num_predict=131072, and a 3600s request "
                    "timeout for authoring"
                )
        if self.temperature != 0.3 or self.author_temperature != 0.3:
            raise ValueError("registered pilot temperatures must both equal 0.3")
        expected_player_max_tokens = (
            131_072 if self.runtime_profile == "forced_diagnostic_v2" else 8192
        )
        expected_player_num_ctx = (
            202_752 if self.runtime_profile == "forced_diagnostic_v2" else 8192
        )
        if (
            self.player_max_tokens != expected_player_max_tokens
            or self.player_num_ctx != expected_player_num_ctx
            or self.max_tool_calls != 5
        ):
            if self.runtime_profile == "forced_diagnostic_v2":
                raise ValueError(
                    "forced diagnostic requires glm-5.1:cloud gameplay "
                    "num_ctx=202752, num_predict=131072, and max_tool_calls=5"
                )
            raise ValueError("registered pilot token/tool limits differ")
        if self.player_prompt_algo != "react":
            raise ValueError("the registered memory protocol requires react")
        if (
            self.player_name != "pokechamp"
            or self.opponent_name != "abyssal"
            or self.battle_format != "gen9ou"
            or self.enable_llm_lead_selection is not True
        ):
            raise ValueError(
                "registered pilot requires pokechamp vs abyssal, gen9ou, and LLM lead"
            )
        from .evolution.authoring import assert_same_backbone

        if self.runtime_profile == "registered_pilot":
            assert_same_backbone(self.author_backend, self.player_backend)
        expected_author_prompt_hash = _source_contract_hash(
            project_root, ("pokechamp/memory/evolution/authoring.py",)
        )
        if self.author_prompt_hash != expected_author_prompt_hash:
            raise ValueError("author_prompt_hash differs from the authoring contract")
        expected_prompt_files = (
            "pokechamp/agents/react_agent.py",
            "pokechamp/agents/common.py",
            "pokechamp/langchain_player.py",
            "pokechamp/prompts.py",
        )
        if self.prompt_contract_files != expected_prompt_files:
            raise ValueError("registered prompt-contract files differ")
        reserved = {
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
            "--N",
            "--team_mode",
            "--team_manifest",
            "--team_offset",
            "--seed",
            "--log_dir",
            "--memory_mode",
            "--memory_layers",
            "--memory_store",
            "--memory_snapshot",
            "--memory_experience_index",
            "--assignment_id",
            "--result_path",
            "--lifecycle_path",
            "--block_result_path",
            "--block_lifecycle_path",
        }
        if self.runner_args:
            overlap = reserved & {
                str(token).split("=", 1)[0] for token in self.runner_args
            }
            detail = f"; protocol-owned={sorted(overlap)}" if overlap else ""
            raise ValueError(
                "registered pilot does not permit additional runner_args" + detail
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "runtime_profile": self.runtime_profile,
            "script": str(self.script.resolve()),
            "python": self.python,
            "cwd": str(self.cwd.resolve()),
            "timeout_seconds": self.timeout_seconds,
            "player_backend": self.player_backend,
            "player_model_version": self.player_model_version,
            "player_name": self.player_name,
            "player_prompt_algo": self.player_prompt_algo,
            "opponent_name": self.opponent_name,
            "battle_format": self.battle_format,
            "temperature": self.temperature,
            "player_max_tokens": self.player_max_tokens,
            "player_num_ctx": self.player_num_ctx,
            "max_tool_calls": self.max_tool_calls,
            "enable_llm_lead_selection": self.enable_llm_lead_selection,
            "runner_args": list(self.runner_args),
            "prompt_contract_files": list(self.prompt_contract_files),
            "showdown_dir": str(self.showdown_dir.resolve()),
            "showdown_endpoint": (f"http://{self.showdown_host}:{self.showdown_port}"),
            "llm_endpoint_mode": "local_client",
            "author_backend": self.author_backend,
            "author_model_version": self.author_model_version,
            "author_temperature": self.author_temperature,
            "author_prompt_hash": self.author_prompt_hash,
            "author_max_tokens": self.author_max_tokens,
            "author_num_ctx": self.author_num_ctx,
            "author_thinking": self.author_thinking,
            "ollama_request_timeout_seconds": self.ollama_request_timeout_seconds,
        }

    def base_battle_args(self) -> list[str]:
        result = [
            "--player_backend",
            self.player_backend,
            "--player_name",
            self.player_name,
            "--player_prompt_algo",
            self.player_prompt_algo,
            "--opponent_name",
            self.opponent_name,
            "--battle_format",
            self.battle_format,
            "--temperature",
            str(self.temperature),
            "--max_tokens",
            str(self.player_max_tokens),
            "--num_ctx",
            str(self.player_num_ctx),
            "--max_tool_calls",
            str(self.max_tool_calls),
        ]
        if self.enable_llm_lead_selection:
            result.append("--enable_llm_lead_selection")
        result.extend(self.runner_args)
        return result

    def subprocess_environment(self) -> dict[str, str]:
        """Force protocol-owned endpoint routing for every gameplay process."""

        environment = dict(os.environ)
        environment["SHOWDOWN_PORT"] = str(self.showdown_port)
        for name, value in REGISTERED_PROCESS_ENVIRONMENT.items():
            if value is None:
                environment.pop(name, None)
            else:
                environment[name] = value
        environment["POKECHAMP_OLLAMA_CLOUD_REQUEST_TIMEOUT_SECONDS"] = str(
            self.ollama_request_timeout_seconds
        )
        return environment

    def apply_registered_process_environment(self) -> None:
        """Pin in-process authoring controls; hash seed must predate startup."""

        if os.environ.get("PYTHONHASHSEED") != "0":
            raise ValueError("launch the protocol controller with PYTHONHASHSEED=0")
        if sys.flags.no_user_site != 1:
            raise ValueError("launch the protocol controller with PYTHONNOUSERSITE=1")
        for name, value in REGISTERED_PROCESS_ENVIRONMENT.items():
            if value is None:
                os.environ.pop(name, None)
            elif name not in {"PYTHONHASHSEED", "PYTHONNOUSERSITE"}:
                os.environ[name] = value
        os.environ["POKECHAMP_OLLAMA_CLOUD_REQUEST_TIMEOUT_SECONDS"] = str(
            self.ollama_request_timeout_seconds
        )


@dataclass(frozen=True, slots=True)
class JobContext:
    job: Mapping[str, Any]
    job_dir: Path
    manifest_path: Path
    manifest_hash: str
    snapshot_hash: str
    experience_index: int
    result_path: Path
    lifecycle_path: Path
    log_dir: Path


@dataclass(frozen=True, slots=True)
class JobExecution:
    envelope: Mapping[str, Any]
    child_hash: str | None = None
    postrun: Mapping[str, Any] | None = None


class FrozenJobExecutor(Protocol):
    def render(self, context: JobContext) -> Sequence[str]:
        pass

    def run(self, context: JobContext) -> JobExecution:
        pass

    def render_reliability_block(self, contexts: Sequence[JobContext]) -> Sequence[str]:
        pass

    def run_reliability_block(
        self, contexts: Sequence[JobContext]
    ) -> Mapping[str, JobExecution]:
        pass


class TrainingJobExecutor(Protocol):
    def render(self, context: JobContext, assignment: Assignment) -> Sequence[str]:
        pass

    def run(self, context: JobContext, assignment: Assignment) -> JobExecution:
        pass


def _single_command(
    runtime: ProtocolRuntimeConfig,
    snapshot_root: Path,
    context: JobContext,
    *,
    result_path: Path | None = None,
    lifecycle_path: Path | None = None,
) -> list[str]:
    job = context.job
    result = [
        runtime.python,
        str(runtime.script),
        *runtime.base_battle_args(),
        "--N",
        "1",
        "--team_mode",
        "fixed",
        "--team_manifest",
        str(context.manifest_path),
        "--team_offset",
        str(job["matchup_index"]),
        "--seed",
        str(job["lineage_seed"]),
        "--log_dir",
        str(context.log_dir),
        "--memory_mode",
        str(job["memory_mode"]),
        "--memory_layers",
        str(job["memory_layers"]),
        "--memory_store",
        str(snapshot_root),
        "--memory_snapshot",
        context.snapshot_hash,
        "--memory_experience_index",
        str(context.experience_index),
        "--assignment_id",
        str(job["job_id"]),
        "--result_path",
        str(result_path or context.result_path),
        "--lifecycle_path",
        str(lifecycle_path or context.lifecycle_path),
    ]
    return result


class SubprocessProtocolExecutor:
    """Frozen evaluator with pre-action-only retries and N=10 hydration."""

    def __init__(
        self,
        *,
        root: Path,
        snapshot_root: Path,
        runtime: ProtocolRuntimeConfig,
        max_pre_action_retries: int = 3,
    ) -> None:
        if max_pre_action_retries != 3:
            raise ValueError("the registered protocol requires exactly 3 retries")
        self.root = root
        self.snapshot_root = snapshot_root
        self.runtime = runtime
        self.max_pre_action_retries = max_pre_action_retries

    def render(self, context: JobContext) -> Sequence[str]:
        return _single_command(self.runtime, self.snapshot_root, context)

    def _block_paths(self) -> RunnerPaths:
        directory = self.root / "blocks" / RELIABILITY_BLOCK_ID
        return RunnerPaths(
            assignment_dir=directory,
            result_path=directory / "block-result.json",
            lifecycle_path=directory / "block-lifecycle.jsonl",
            log_dir=directory / "battle",
        )

    def render_reliability_block(self, contexts: Sequence[JobContext]) -> Sequence[str]:
        self._validate_block_contexts(contexts)
        first = contexts[0]
        paths = self._block_paths()
        return [
            self.runtime.python,
            str(self.runtime.script),
            *self.runtime.base_battle_args(),
            "--N",
            "10",
            "--team_mode",
            "fixed",
            "--team_manifest",
            str(first.manifest_path),
            "--team_offset",
            str(first.job["matchup_index"]),
            "--seed",
            str(first.job["lineage_seed"]),
            "--log_dir",
            str(paths.log_dir),
            "--memory_mode",
            str(first.job["memory_mode"]),
            "--memory_layers",
            str(first.job["memory_layers"]),
            "--memory_store",
            str(self.snapshot_root),
            "--memory_snapshot",
            first.snapshot_hash,
            "--memory_experience_index",
            str(first.experience_index),
            "--assignment_id",
            RELIABILITY_BLOCK_ID,
            "--block_result_path",
            str(paths.result_path),
            "--block_lifecycle_path",
            str(paths.lifecycle_path),
        ]

    @staticmethod
    def _validate_block_contexts(contexts: Sequence[JobContext]) -> None:
        if len(contexts) != 10:
            raise ProtocolIdentityError("EXP-075 block must contain ten rows")
        expected_ids = [f"job-{index:04d}" for index in range(2, 12)]
        if [str(context.job["job_id"]) for context in contexts] != expected_ids:
            raise ProtocolIdentityError("EXP-075 block rows are not canonical")
        if any(
            context.job.get("stage") != "exp075_n10"
            or context.job.get("matchup_index") != index
            for index, context in enumerate(contexts)
        ):
            raise ProtocolIdentityError("EXP-075 block matchup order differs")
        identity = {
            (
                str(context.manifest_path),
                context.manifest_hash,
                context.snapshot_hash,
                context.experience_index,
                context.job.get("memory_mode"),
                context.job.get("memory_layers"),
                context.job.get("lineage_seed"),
            )
            for context in contexts
        }
        if len(identity) != 1:
            raise ProtocolIdentityError("EXP-075 block runtime identity differs")

    @staticmethod
    def _lifecycle_started(path: Path, assignment_id: str) -> bool:
        events = SubprocessBattleRunner.lifecycle_events(path)
        if any(event.get("assignment_id") != assignment_id for event in events):
            raise JobExecutionError("lifecycle assignment identity differs")
        return any(event.get("event_type") == "battle_started" for event in events)

    def _run_process(
        self,
        *,
        assignment_id: str,
        command: Sequence[str],
        paths: RunnerPaths,
    ) -> Mapping[str, Any]:
        paths.assignment_dir.mkdir(parents=True, exist_ok=True)
        paths.log_dir.mkdir(parents=True, exist_ok=True)
        journal = EventJournal(paths.assignment_dir / "attempts.jsonl")
        if paths.result_path.is_file():
            return _mapping(paths.result_path)
        if self._lifecycle_started(paths.lifecycle_path, assignment_id):
            raise JobExecutionError("battle started without a durable result")
        failed = sum(
            event["event_type"] == "pre_action_transport_failure"
            for event in journal.for_assignment(assignment_id)
        )
        command_hash = sha256_bytes(canonical_json_bytes(list(command)))
        while failed <= self.max_pre_action_retries:
            attempt = failed + 1
            output_path = paths.assignment_dir / "runner-output.log"
            with output_path.open("ab") as output:
                try:
                    completed = subprocess.run(
                        list(command),
                        cwd=self.runtime.cwd,
                        env=self.runtime.subprocess_environment(),
                        stdout=output,
                        stderr=subprocess.STDOUT,
                        timeout=self.runtime.timeout_seconds,
                        check=False,
                    )
                    returncode = completed.returncode
                except subprocess.TimeoutExpired as exc:
                    returncode = -1
                    output.write(f"\nrunner timeout: {exc}\n".encode("utf-8"))
                output.flush()
                os.fsync(output.fileno())
            fsync_directory(output_path.parent)
            if paths.result_path.is_file():
                return _mapping(paths.result_path)
            if self._lifecycle_started(paths.lifecycle_path, assignment_id):
                raise JobExecutionError(
                    f"battle started without a durable result (exit={returncode})"
                )
            journal.append(
                "pre_action_transport_failure",
                assignment_id=assignment_id,
                idempotency_key=f"pre-action-{attempt}",
                payload={
                    "attempt": attempt,
                    "returncode": returncode,
                    "command_sha256": command_hash,
                },
            )
            failed = attempt
        raise JobExecutionError("pre-action transport retries exhausted")

    def run(self, context: JobContext) -> JobExecution:
        paths = RunnerPaths(
            context.job_dir,
            context.result_path,
            context.lifecycle_path,
            context.log_dir,
        )
        envelope = self._run_process(
            assignment_id=str(context.job["job_id"]),
            command=self.render(context),
            paths=paths,
        )
        return JobExecution(envelope=envelope)

    @staticmethod
    def _verified_artifact_path(
        artifacts: Mapping[str, Any],
        label: str,
        *,
        required: bool,
        expected: Path,
    ) -> Path | None:
        descriptor = artifacts.get(label)
        if not isinstance(descriptor, Mapping):
            if required:
                raise JobExecutionError(f"block result lacks {label}")
            return None
        raw_path = descriptor.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            raise JobExecutionError(f"block {label} descriptor has no path")
        path = Path(raw_path)
        if descriptor.get("exists") is not True:
            if required:
                raise JobExecutionError(f"block {label} was not recorded")
            return None
        if not path.is_file() or path.is_symlink():
            raise JobExecutionError(f"block {label} artifact is invalid")
        try:
            if path.resolve(strict=True) != expected.resolve(strict=True):
                raise JobExecutionError(f"block {label} path escapes its log directory")
        except FileNotFoundError as exc:
            raise JobExecutionError(f"block {label} artifact is missing") from exc
        if descriptor.get("bytes") != path.stat().st_size:
            raise JobExecutionError(f"block {label} byte count differs")
        if descriptor.get("sha256") != sha256_file(path):
            raise JobExecutionError(f"block {label} digest differs")
        return path

    @staticmethod
    def _read_jsonl(source: Path | None) -> list[Mapping[str, Any]]:
        rows: list[Mapping[str, Any]] = []
        if source is None:
            return rows
        with source.open("rb") as stream:
            for line_number, raw in enumerate(stream, start=1):
                if not raw.strip():
                    continue
                try:
                    value = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise JobExecutionError(
                        f"invalid block JSONL {source}:{line_number}"
                    ) from exc
                if not isinstance(value, Mapping):
                    raise JobExecutionError(
                        f"non-object block JSONL {source}:{line_number}"
                    )
                rows.append(value)
        return rows

    @staticmethod
    def _filter_jsonl(
        source_rows: Sequence[Mapping[str, Any]], target: Path, battle_tag: str
    ) -> dict[str, Any]:
        rows = [row for row in source_rows if row.get("battle_tag") == battle_tag]
        raw = b"".join(canonical_json_bytes(row, newline=True) for row in rows)
        _write_or_verify_bytes(target, raw)
        descriptor = artifact_descriptor(raw, records=len(rows))
        return {"path": str(target.resolve()), "exists": True, **descriptor}

    @staticmethod
    def _validate_block_totals(block: Mapping[str, Any]) -> None:
        battles = block.get("battles")
        summary = block.get("summary")
        if not isinstance(battles, list) or len(battles) != 10:
            raise JobExecutionError(
                "continuous reliability result must have ten battles"
            )
        if not isinstance(summary, Mapping):
            raise JobExecutionError("continuous reliability summary is missing")
        totals = {
            "total_prompt_tokens": sum(
                int(row.get("prompt_tokens", 0)) for row in battles
            ),
            "total_completion_tokens": sum(
                int(row.get("completion_tokens", 0)) for row in battles
            ),
            "total_in_turn_llm_calls": sum(
                int(row.get("llm_calls", 0)) for row in battles
            ),
            "total_preview_llm_calls": sum(
                int((row.get("preview_retry") or {}).get("attempt_count", 0) or 0)
                for row in battles
            ),
        }
        totals["total_llm_calls_including_preview"] = (
            totals["total_in_turn_llm_calls"] + totals["total_preview_llm_calls"]
        )
        for field, expected in totals.items():
            if summary.get(field) != expected:
                raise JobExecutionError(
                    f"continuous reliability {field} does not equal battle sum"
                )
        aggregate_checks = {
            "preview_first_response_empty": sum(
                bool((row.get("preview_retry") or {}).get("first_response_empty"))
                for row in battles
            ),
            "preview_retry_exhausted": sum(
                bool((row.get("preview_retry") or {}).get("retry_exhausted"))
                for row in battles
            ),
            "preview_retry_attempts": sum(
                int((row.get("preview_retry") or {}).get("retry_count", 0) or 0)
                for row in battles
            ),
            "preview_retry_successes": sum(
                (row.get("preview_retry") or {}).get("retry_success") is True
                for row in battles
            ),
            "preview_retry_failures": sum(
                (row.get("preview_retry") or {}).get("retry_success") is False
                for row in battles
            ),
            "preview_cloud_gate_timeouts": sum(
                bool((row.get("preview_retry") or {}).get("cloud_gate_timed_out"))
                for row in battles
            ),
            "json_parse_failures": sum(
                int(row.get("json_parse_failures", 0)) for row in battles
            ),
            "action_fallbacks": sum(
                int(row.get("action_fallbacks", 0)) for row in battles
            ),
        }
        for field, expected in aggregate_checks.items():
            if summary.get(field) != expected:
                raise JobExecutionError(
                    f"continuous reliability {field} does not equal battle sum"
                )
        duration_fields = {
            "preview_cloud_gate_wait_seconds": "cloud_gate_wait_seconds",
            "preview_cloud_gate_hold_seconds": "cloud_gate_hold_seconds",
        }
        for field, retry_field in duration_fields.items():
            value = summary.get(field)
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or value < 0
            ):
                raise JobExecutionError(f"continuous reliability {field} is invalid")
            duration_expected = round(
                sum(
                    float((row.get("preview_retry") or {}).get(retry_field, 0) or 0)
                    for row in battles
                ),
                3,
            )
            if value != duration_expected:
                raise JobExecutionError(
                    f"continuous reliability {field} does not equal battle sum"
                )

    def _hydrate_block(
        self,
        contexts: Sequence[JobContext],
        block: Mapping[str, Any],
    ) -> dict[str, JobExecution]:
        if block.get("schema") != "pokechamp-reliability-block-result-v1":
            raise JobExecutionError("unknown continuous reliability result schema")
        if block.get("assignment_id") != RELIABILITY_BLOCK_ID:
            raise JobExecutionError("continuous reliability assignment differs")
        self._validate_block_totals(block)
        config = block.get("config")
        provenance = block.get("provenance")
        artifacts = block.get("artifacts")
        battles = block.get("battles")
        if not all(
            isinstance(value, Mapping) for value in (config, provenance, artifacts)
        ):
            raise JobExecutionError("continuous reliability metadata is incomplete")
        assert isinstance(config, Mapping)
        assert isinstance(provenance, Mapping)
        assert isinstance(artifacts, Mapping)
        block_paths = self._block_paths()
        if (
            Path(str(artifacts.get("log_dir", ""))).resolve()
            != block_paths.log_dir.resolve()
        ):
            raise JobExecutionError("continuous reliability log directory differs")
        expected_paths = {
            "decisions_jsonl": block_paths.log_dir / "memory" / "decisions.jsonl",
            "terminal_jsonl": block_paths.log_dir / "memory" / "terminal.jsonl",
            "langgraph_llm_log": block_paths.log_dir / "langgraph_llm_log.jsonl",
            "langgraph_tool_log": block_paths.log_dir / "langgraph_tool_log.jsonl",
            "preview_llm_log": block_paths.log_dir / "preview_llm_log.jsonl",
        }
        sources = {
            "decisions_jsonl": self._verified_artifact_path(
                artifacts,
                "decisions_jsonl",
                required=True,
                expected=expected_paths["decisions_jsonl"],
            ),
            "terminal_jsonl": self._verified_artifact_path(
                artifacts,
                "terminal_jsonl",
                required=True,
                expected=expected_paths["terminal_jsonl"],
            ),
            "langgraph_llm_log": self._verified_artifact_path(
                artifacts,
                "langgraph_llm_log",
                required=True,
                expected=expected_paths["langgraph_llm_log"],
            ),
            "langgraph_tool_log": self._verified_artifact_path(
                artifacts,
                "langgraph_tool_log",
                required=False,
                expected=expected_paths["langgraph_tool_log"],
            ),
            "preview_llm_log": self._verified_artifact_path(
                artifacts,
                "preview_llm_log",
                required=True,
                expected=expected_paths["preview_llm_log"],
            ),
        }
        assert isinstance(battles, list)
        battle_tags = [
            battle.get("battle_tag") if isinstance(battle, Mapping) else None
            for battle in battles
        ]
        if (
            any(not isinstance(tag, str) or not tag for tag in battle_tags)
            or len(set(battle_tags)) != 10
        ):
            raise JobExecutionError("continuous reliability battle tags are not unique")
        source_rows = {
            label: self._read_jsonl(source) for label, source in sources.items()
        }
        allowed_tags = set(battle_tags)
        for label, all_rows in source_rows.items():
            if any(row.get("battle_tag") not in allowed_tags for row in all_rows):
                raise JobExecutionError(f"continuous {label} contains another battle")
            if label != "langgraph_tool_log" and any(
                not any(row.get("battle_tag") == tag for row in all_rows)
                for tag in battle_tags
            ):
                raise JobExecutionError(f"continuous {label} is missing a battle")
            identities: list[Any]
            if label == "decisions_jsonl":
                identities = [
                    (row.get("battle_tag"), row.get("turn"), row.get("decision_index"))
                    for row in all_rows
                ]
            elif label == "langgraph_llm_log":
                identities = [
                    (
                        row.get("battle_tag"),
                        row.get("turn"),
                        row.get("decision_index"),
                        row.get("llm_call_in_turn"),
                    )
                    for row in all_rows
                ]
            elif label in {"terminal_jsonl", "preview_llm_log"}:
                identities = [(row.get("battle_tag"),) for row in all_rows]
            elif label == "langgraph_tool_log":
                identities = [
                    (
                        row.get("battle_tag"),
                        row.get("turn"),
                        row.get("decision_index"),
                        (row.get("tool_call") or {}).get("id"),
                    )
                    for row in all_rows
                ]
            else:
                identities = [
                    sha256_bytes(canonical_json_bytes(row)) for row in all_rows
                ]
            if len(identities) != len(set(identities)):
                raise JobExecutionError(f"continuous {label} has duplicate identities")
        result: dict[str, JobExecution] = {}
        for index, (context, battle) in enumerate(zip(contexts, battles)):
            if not isinstance(battle, Mapping):
                raise JobExecutionError(
                    "continuous reliability battle is not an object"
                )
            if battle.get("battle_index") != index:
                raise JobExecutionError("continuous reliability battle order differs")
            battle_tag = battle.get("battle_tag")
            if not isinstance(battle_tag, str) or not battle_tag:
                raise JobExecutionError("continuous reliability battle tag is missing")
            artifact_dir = context.job_dir / "hydrated-artifacts"
            filtered = {
                label: self._filter_jsonl(
                    source_rows[label],
                    artifact_dir
                    / (
                        "memory"
                        if label in {"decisions_jsonl", "terminal_jsonl"}
                        else ""
                    )
                    / {
                        "decisions_jsonl": "decisions.jsonl",
                        "terminal_jsonl": "terminal.jsonl",
                        "langgraph_llm_log": "langgraph_llm_log.jsonl",
                        "langgraph_tool_log": "langgraph_tool_log.jsonl",
                        "preview_llm_log": "preview_llm_log.jsonl",
                    }[label],
                    battle_tag,
                )
                for label in sources
            }
            hydrated_config = dict(config)
            hydrated_config.update(
                {
                    "team_offset": context.job["matchup_index"],
                    "memory_mode": context.job["memory_mode"],
                    "memory_layers": context.job["memory_layers"],
                    "memory_snapshot": context.snapshot_hash,
                    "memory_snapshot_hash": context.snapshot_hash,
                    "memory_store_hash_start": battle.get("memory_store_hash_start"),
                    "memory_experience_index": context.experience_index,
                }
            )
            envelope = {
                "schema": "pokechamp-evolution-battle-result-v1",
                "assignment_id": context.job["job_id"],
                "committed_at": block.get("committed_at"),
                "config": hydrated_config,
                "provenance": dict(provenance),
                "battle": dict(battle),
                "artifacts": {
                    "log_dir": str(artifact_dir.resolve()),
                    **filtered,
                },
            }
            result[str(context.job["job_id"])] = JobExecution(envelope=envelope)
        return result

    def run_reliability_block(
        self, contexts: Sequence[JobContext]
    ) -> Mapping[str, JobExecution]:
        self._validate_block_contexts(contexts)
        paths = self._block_paths()
        block = self._run_process(
            assignment_id=RELIABILITY_BLOCK_ID,
            command=self.render_reliability_block(contexts),
            paths=paths,
        )
        return self._hydrate_block(contexts, block)


def _postrun_audit(
    snapshot: Snapshot,
    assignment_id: str,
    *,
    include_episode_mechanics_failures: bool = False,
) -> dict[str, Any]:
    """Extract explicit per-assignment authoring gates from immutable audit."""

    audit = snapshot.audit
    updates = [
        row
        for row in audit.get("postbattle_updates", ())
        if isinstance(row, Mapping) and row.get("assignment_id") == assignment_id
    ]
    if len(updates) != 1:
        raise JobExecutionError("child audit lacks one postbattle update")
    candidate_attempts = [
        row
        for row in audit.get("candidate_attempts", ())
        if isinstance(row, Mapping) and row.get("assignment_id") == assignment_id
    ]
    exposures = [
        row
        for row in audit.get("probation_exposures", ())
        if isinstance(row, Mapping) and row.get("assignment_id") == assignment_id
    ]
    freezes = [
        row
        for row in audit.get("probation_freezes", ())
        if isinstance(row, Mapping) and row.get("assignment_id") == assignment_id
    ]
    guide_attempts = [
        row
        for row in audit.get("guide_attempts", ())
        if isinstance(row, Mapping) and row.get("assignment_id") == assignment_id
    ]
    gates = [
        gate
        for attempt in (*candidate_attempts, *guide_attempts)
        for gate in attempt.get("gates", ())
        if isinstance(gate, Mapping)
    ]
    public_failures = sum(
        gate.get("gate") == "public_info" and gate.get("passed") is not True
        for gate in gates
    )
    mechanics_failures = sum(
        gate.get("gate") == "mechanics" and gate.get("passed") is not True
        for gate in gates
    )
    hard_harm = sum(
        bool(verdict.get("hard_harm"))
        for attempt in candidate_attempts
        for verdict in attempt.get("replay_verdicts", ())
        if isinstance(verdict, Mapping)
    ) + sum(
        bool((exposure.get("judge") or {}).get("hard_harm"))
        for exposure in exposures
        if isinstance(exposure.get("judge"), Mapping)
    )
    trigger_gates = [gate for gate in gates if gate.get("gate") == "source_trigger"]
    trigger_passes = sum(gate.get("passed") is True for gate in trigger_gates)
    if len(candidate_attempts) > 1:
        raise JobExecutionError("child audit has multiple candidate attempts")
    update = updates[0]
    if include_episode_mechanics_failures:
        mechanics_failures += sum(
            gate.get("gate") == "mechanics" and gate.get("passed") is not True
            for gate in update.get("episode_gates", ())
            if isinstance(gate, Mapping)
        )
    candidate_disposition = str(update.get("candidate_disposition", "none"))
    if candidate_attempts and str(candidate_attempts[0].get("disposition", "")) != (
        candidate_disposition
    ):
        raise JobExecutionError("candidate disposition differs from update audit")
    dispositions: dict[str, int] = {candidate_disposition: 1}
    for attempt in (*guide_attempts, *exposures, *freezes):
        disposition = str(attempt.get("disposition", "") or "")
        if disposition:
            dispositions[disposition] = dispositions.get(disposition, 0) + 1
    return {
        "status": "published",
        "completed": True,
        "hidden_leak_count": public_failures,
        "postrun_failures": 0,
        "hard_harm_count": hard_harm,
        "protected_split_violations": 0,
        "public_validation_failures": public_failures,
        "mechanics_validation_failures": mechanics_failures,
        "candidate_disposition": candidate_disposition,
        "candidate_dispositions": dict(sorted(dispositions.items())),
        "trigger_precision_numerator": trigger_passes,
        "trigger_precision_denominator": len(trigger_gates),
        "trigger_precision": (
            trigger_passes / len(trigger_gates) if trigger_gates else None
        ),
    }


def _postrun_failure_count(orchestrator: Any, assignment_id: str) -> int:
    """Count durable postrun failures for one assignment."""

    return sum(
        event.get("event_type") == "postrun_attempt_failed"
        for event in orchestrator.journal.for_assignment(assignment_id)
    )


def _run_orchestrator_assignment(orchestrator: Any, assignment: Assignment) -> Any:
    """Retry only failures that the orchestrator durably classified as postrun."""

    while True:
        failures_before = _postrun_failure_count(orchestrator, assignment.assignment_id)
        try:
            return orchestrator.run_assignment(assignment)
        except (FatalAssignmentError, PostrunExhaustedError):
            raise
        except Exception:
            failures_after = _postrun_failure_count(
                orchestrator, assignment.assignment_id
            )
            if failures_after <= failures_before:
                raise
            # The committed battle result makes the next call postrun-only;
            # EvolutionOrchestrator owns and enforces the retry budget.


class OrchestratedTrainingExecutor:
    """Adapter that runs the existing immutable post-battle orchestrator."""

    def __init__(
        self,
        *,
        evolution_root: Path,
        snapshot_root: Path,
        train_manifest: Path,
        runtime: ProtocolRuntimeConfig,
        protected_ledger: ProtectedSplitLedger,
        evolution_policy: str = "gated",
        require_skill_candidate: bool = False,
        max_lineage_candidates: int = 6,
        max_experience_index: int = 30,
        checkpoints: frozenset[int] = frozenset({10, 20, 30}),
        guide_checkpoints: frozenset[int] = frozenset({10, 20, 30}),
    ) -> None:
        if evolution_policy not in {"gated", "diagnostic_force_active"}:
            raise ValueError(f"unsupported evolution policy: {evolution_policy}")
        if evolution_policy == "gated" and require_skill_candidate:
            raise ValueError(
                "registered gated evolution cannot require a skill candidate"
            )
        if max_lineage_candidates <= 0:
            raise ValueError("max_lineage_candidates must be positive")
        if max_experience_index <= 0:
            raise ValueError("max_experience_index must be positive")
        if any(
            type(index) is not int or index <= 0 or index > max_experience_index
            for index in checkpoints | guide_checkpoints
        ):
            raise ValueError("training checkpoints must fit the lineage horizon")
        if evolution_policy == "gated" and (
            max_experience_index != 30
            or checkpoints != frozenset({10, 20, 30})
            or guide_checkpoints != frozenset({10, 20, 30})
        ):
            raise ValueError("registered gated evolution requires the S30 horizon")
        self.evolution_root = evolution_root
        self.snapshot_root = snapshot_root
        self.train_manifest = train_manifest
        self.runtime = runtime
        self.protected_ledger = protected_ledger
        self.evolution_policy = evolution_policy
        self.require_skill_candidate = require_skill_candidate
        self.max_lineage_candidates = max_lineage_candidates
        self.max_experience_index = max_experience_index
        self.checkpoints = frozenset(checkpoints)
        self.guide_checkpoints = frozenset(guide_checkpoints)

    def _paths(self, assignment: Assignment) -> RunnerPaths:
        directory = (
            self.evolution_root
            / "lineages"
            / _safe_component(assignment.lineage_id)
            / "assignments"
            / f"{assignment.experience_index:04d}"
        )
        return RunnerPaths(
            directory,
            directory / "battle-result.json",
            directory / "battle-lifecycle.jsonl",
            directory / "battle",
        )

    def render(self, context: JobContext, assignment: Assignment) -> Sequence[str]:
        paths = self._paths(assignment)
        rendered = JobContext(
            job=context.job,
            job_dir=paths.assignment_dir,
            manifest_path=Path(assignment.manifest_path),
            manifest_hash=assignment.manifest_hash,
            snapshot_hash=assignment.parent_hash,
            experience_index=assignment.experience_index,
            result_path=paths.result_path,
            lifecycle_path=paths.lifecycle_path,
            log_dir=paths.log_dir,
        )
        return _single_command(self.runtime, self.snapshot_root, rendered)

    def run(self, context: JobContext, assignment: Assignment) -> JobExecution:
        from .evolution.authoring import (
            DurableModelAuthor,
            DurableModelReplayJudge,
            DurableResponseStore,
            LangChainJsonTextModel,
            ModelIdentity,
            assert_same_backbone,
        )
        from .evolution.gates import BuiltinPokemonMechanicsValidator
        from .evolution.postbattle import PostBattleUpdater
        from .evolution.runner import SubprocessBattleRunner, SubprocessRunnerConfig

        self.runtime.apply_registered_process_environment()
        allow_cross_backbone = (
            self.evolution_policy == "diagnostic_force_active"
            and self.runtime.runtime_profile == "forced_diagnostic_v2"
        )
        if self.runtime.runtime_profile == "forced_diagnostic_v2" and not (
            allow_cross_backbone
            and self.require_skill_candidate
            and self.max_experience_index <= 50
        ):
            raise JobExecutionError(
                "forced_diagnostic_v2 requires force-active training through S50"
            )
        if self.max_experience_index > 30 and not allow_cross_backbone:
            raise JobExecutionError(
                "a lineage beyond S30 is allowed only in forced_diagnostic_v2"
            )
        if not allow_cross_backbone:
            assert_same_backbone(
                self.runtime.author_backend, self.runtime.player_backend
            )
        paths = self._paths(assignment)
        identity = ModelIdentity(
            backend=self.runtime.author_backend,
            model_version=self.runtime.author_model_version,
            temperature=self.runtime.author_temperature,
            prompt_hash=self.runtime.author_prompt_hash,
        )
        responses = DurableResponseStore(
            paths.assignment_dir / "postrun" / "raw-model-responses", identity
        )
        model = LangChainJsonTextModel(
            identity,
            max_tokens=self.runtime.author_max_tokens,
            num_ctx=self.runtime.author_num_ctx,
            think=self.runtime.author_thinking,
        )
        updater = PostBattleUpdater(
            author=DurableModelAuthor(
                model=model,
                identity=identity,
                response_store=responses,
                require_skill_candidate=self.require_skill_candidate,
                allow_cross_backbone=allow_cross_backbone,
            ),
            mechanics=BuiltinPokemonMechanicsValidator(),
            replay_judge=DurableModelReplayJudge(
                model=model,
                identity=identity,
                response_store=responses,
                allow_cross_backbone=allow_cross_backbone,
            ),
            max_lineage_candidates=self.max_lineage_candidates,
            evolution_policy=self.evolution_policy,
            guide_checkpoints=self.guide_checkpoints,
        )
        runner = SubprocessBattleRunner(
            SubprocessRunnerConfig(
                snapshot_root=self.snapshot_root,
                team_manifest=self.train_manifest,
                script=self.runtime.script,
                python=self.runtime.python,
                cwd=self.runtime.cwd,
                timeout_seconds=self.runtime.timeout_seconds,
                memory_layers=str(context.job["memory_layers"]),
                base_args=tuple(self.runtime.base_battle_args()),
                showdown_port=self.runtime.showdown_port,
            )
        )
        orchestrator = EvolutionOrchestrator(
            self.evolution_root,
            snapshots=SnapshotRepository(self.snapshot_root),
            runner=runner,
            updater=updater,
            protected_ledger=self.protected_ledger,
            max_pre_action_retries=3,
            max_postrun_retries=3,
            max_experience_index=self.max_experience_index,
            checkpoints=self.checkpoints,
        )
        outcome = _run_orchestrator_assignment(orchestrator, assignment)
        envelope = _mapping(paths.result_path)
        child = SnapshotRepository(self.snapshot_root).open(outcome.child_hash)
        return JobExecution(
            envelope=envelope,
            child_hash=child.snapshot_hash,
            postrun=_postrun_audit(
                child,
                assignment.assignment_id,
                include_episode_mechanics_failures=(
                    self.evolution_policy == "diagnostic_force_active"
                ),
            ),
        )


class AgenticSTSProtocolController:
    """Execute/resume the exact registered 326-row protocol in schedule order."""

    def __init__(
        self,
        *,
        root: Path | str,
        schedule: Mapping[str, Any],
        manifests: ProtocolManifests,
        frozen_artifacts: ProtocolFrozenArtifacts,
        snapshots: SnapshotRepository,
        p0_hash: str,
        prior_protected_ledger: Mapping[str, Any],
        prior_protected_ledger_sha256: str,
        runtime: ProtocolRuntimeConfig,
        frozen_executor: FrozenJobExecutor,
        training_executor: TrainingJobExecutor,
        authoring_protected_ledger: Mapping[str, Any] | None = None,
        schedule_path: Path | str | None = None,
        prior_protected_ledger_path: Path | str | None = None,
        authoring_protected_ledger_path: Path | str | None = None,
        normalizer: Callable[
            [Mapping[str, Any], Mapping[str, Any]], dict[str, Any]
        ] = normalize_runner_result,
        environment_probe: Callable[[], Mapping[str, Any]] | None = None,
    ) -> None:
        self.root = Path(root)
        self.schedule = copy.deepcopy(dict(schedule))
        if schedule_path is None or prior_protected_ledger_path is None:
            raise ProtocolIdentityError(
                "frozen schedule and prior protected-ledger paths are required"
            )
        self.schedule_path = _require_regular_file(
            Path(schedule_path), "schedule"
        ).resolve()
        self.prior_ledger_path = _require_regular_file(
            Path(prior_protected_ledger_path), "prior protected ledger"
        ).resolve()
        if _mapping(self.schedule_path) != self.schedule:
            raise ProtocolIdentityError("schedule mapping differs from frozen file")
        if _mapping(self.prior_ledger_path) != dict(prior_protected_ledger):
            raise ProtocolIdentityError("prior ledger mapping differs from frozen file")
        self.prior_ledger_value = dict(prior_protected_ledger)
        actual_prior_sha = sha256_file(self.prior_ledger_path)
        if _normalise_hash(prior_protected_ledger_sha256) != actual_prior_sha:
            raise ProtocolIdentityError("prior ledger byte digest differs")
        self.schedule_file_hash = sha256_file(self.schedule_path)
        self.prior_ledger_file_hash = actual_prior_sha
        self.authoring_ledger_path: Path | None = None
        self.authoring_ledger_file_hash: str | None = None
        self.manifests = ProtocolManifests(
            *(
                _require_regular_file(Path(path), f"{split} manifest").resolve()
                for split, path in manifests.as_dict().items()
            )
        )
        holdout_consumption = holdout_consumption_marker_path(self.manifests.holdout)
        if holdout_consumption.exists():
            raise ProtocolIdentityError(
                "registered FINAL HOLDOUT was already consumed: "
                f"{holdout_consumption}"
            )
        self.frozen_artifacts = ProtocolFrozenArtifacts(
            *(
                _require_regular_file(Path(path), label).resolve()
                for label, path in frozen_artifacts.as_dict().items()
            )
        )
        self.frozen_artifact_hashes = {
            label: sha256_file(path)
            for label, path in self.frozen_artifacts.as_dict().items()
        }
        self.pool_ledger_records = read_jsonl(self.frozen_artifacts.pool_ledger)
        self.showdown_legality = _mapping(self.frozen_artifacts.showdown_legality)
        self.frozen_artifact_manifest = _mapping(
            self.frozen_artifacts.artifact_manifest
        )
        self.snapshots = snapshots
        self.p0 = snapshots.open(p0_hash)
        self.p0_admission = validate_p0_bundle(
            audit=self.p0.audit,
            episodes=self.p0.episodes,
            guides=self.p0.guides,
            skills=self.p0.skills,
            battle_format=runtime.battle_format,
        )
        self.runtime = runtime
        self.frozen_executor = frozen_executor
        if runtime.runtime_profile != "registered_pilot":
            raise ProtocolIdentityError(
                "registered protocol requires the registered_pilot runtime profile"
            )
        if getattr(training_executor, "evolution_policy", "gated") != "gated":
            raise ProtocolIdentityError(
                "registered protocol forbids diagnostic evolution policies"
            )
        if getattr(training_executor, "require_skill_candidate", False):
            raise ProtocolIdentityError(
                "registered protocol forbids forced candidate authoring"
            )
        if getattr(training_executor, "max_lineage_candidates", 6) != 6:
            raise ProtocolIdentityError(
                "registered protocol requires the six-candidate lineage cap"
            )
        if getattr(training_executor, "max_experience_index", 30) != 30:
            raise ProtocolIdentityError(
                "registered protocol requires the S30 lineage horizon"
            )
        if getattr(
            training_executor,
            "checkpoints",
            frozenset({10, 20, 30}),
        ) != frozenset({10, 20, 30}):
            raise ProtocolIdentityError(
                "registered protocol requires S10/S20/S30 checkpoints"
            )
        if getattr(
            training_executor,
            "guide_checkpoints",
            frozenset({10, 20, 30}),
        ) != frozenset({10, 20, 30}):
            raise ProtocolIdentityError(
                "registered protocol requires guide checkpoints at S10/S20/S30"
            )
        self.training_executor = training_executor
        self.expected_showdown_commit = self._p0_showdown_commit()
        self.expected_showdown_runtime_sha256 = _normalise_hash(
            self.showdown_legality.get("pokemon_showdown_runtime_sha256")
        )
        self.expected_node_runtime = _validated_node_runtime(
            self.showdown_legality.get("node_runtime")
        )
        expected_evolution_root = (self.root / "evolution").resolve()
        executor_evolution_root = getattr(training_executor, "evolution_root", None)
        if (
            executor_evolution_root is not None
            and Path(executor_evolution_root).resolve() != expected_evolution_root
        ):
            raise ProtocolIdentityError(
                "training executor must use PROTOCOL_ROOT/evolution"
            )
        for executor, label in (
            (frozen_executor, "frozen"),
            (training_executor, "training"),
        ):
            executor_runtime = getattr(executor, "runtime", runtime)
            if executor_runtime != runtime:
                raise ProtocolIdentityError(f"{label} executor runtime differs")
            executor_snapshot_root = getattr(executor, "snapshot_root", snapshots.root)
            if Path(executor_snapshot_root).resolve() != snapshots.root.resolve():
                raise ProtocolIdentityError(
                    f"{label} executor snapshot repository differs"
                )
        self.normalizer = normalizer
        self.manifest_values = {
            split: _mapping(path) for split, path in self.manifests.as_dict().items()
        }
        self.manifest_hashes = {
            split: sha256_file(path) for split, path in self.manifests.as_dict().items()
        }
        self._validate_frozen_inputs()
        generated_ledger = build_authoring_protected_ledger(
            prior_protected_ledger,
            {
                "dev": self.manifest_values["dev"],
                "holdout": self.manifest_values["holdout"],
            },
            prior_ledger_sha256=prior_protected_ledger_sha256,
        )
        if (
            authoring_protected_ledger is not None
            and dict(authoring_protected_ledger) != generated_ledger
        ):
            raise ProtocolIdentityError(
                "frozen authoring ledger differs from effective DEV/HOLDOUT protection"
            )
        if authoring_protected_ledger is not None:
            if authoring_protected_ledger_path is None:
                raise ProtocolIdentityError(
                    "frozen authoring ledger mapping requires its source path"
                )
            authoring_path = _require_regular_file(
                Path(authoring_protected_ledger_path), "authoring protected ledger"
            ).resolve()
            if _mapping(authoring_path) != dict(authoring_protected_ledger):
                raise ProtocolIdentityError(
                    "authoring ledger mapping differs from frozen file"
                )
            self.authoring_ledger_path = authoring_path
            self.authoring_ledger_file_hash = sha256_file(authoring_path)
        if self.authoring_ledger_path is None:
            raise ProtocolIdentityError("frozen authoring protected ledger is required")
        self._validate_artifact_manifest()
        self.authoring_ledger_value = generated_ledger
        self.protected_ledger = ProtectedSplitLedger.from_mapping(
            generated_ledger, source_sha256=prior_protected_ledger_sha256
        )
        self._validate_train_protection()
        self.prompt_contract_hash = _source_contract_hash(
            runtime.project_root, runtime.prompt_contract_files
        )
        self.implementation_contract_files = _implementation_contract_files(
            runtime.project_root
        )
        self.implementation_contract_hash = _source_contract_hash(
            runtime.project_root, self.implementation_contract_files
        )
        self.environment_probe = environment_probe or self._default_environment_probe
        self.environment_pin = dict(self.environment_probe())
        self._validate_environment(self.environment_pin)
        self.protocol_identity = self._build_protocol_identity()
        self.protocol_hash = sha256_bytes(canonical_json_bytes(self.protocol_identity))

    def _p0_showdown_commit(self) -> str:
        game = self.p0.audit.get("game_version")
        commit = (
            game.get("pokemon_showdown_commit") if isinstance(game, Mapping) else None
        )
        if not isinstance(commit, str) or len(commit) != 40:
            raise ProtocolIdentityError("P0 audit has no full Pokemon Showdown commit")
        if set(self.p0.audit.get("immutable_layers", ())) != {"L1", "L2"}:
            raise ProtocolIdentityError("P0 audit does not pin immutable L1/L2")
        return commit

    def _default_environment_probe(self) -> Mapping[str, Any]:
        python_runtime, installed_distributions = _python_environment_identity()
        return {
            "prompt_contract_hash": _source_contract_hash(
                self.runtime.project_root, self.runtime.prompt_contract_files
            ),
            "implementation_contract_hash": _source_contract_hash(
                self.runtime.project_root, self.implementation_contract_files
            ),
            "pokemon_showdown_commit": _git_commit(self.runtime.showdown_dir),
            "pokemon_showdown_runtime_sha256": _normalise_hash(
                showdown_runtime_sha256(self.runtime.showdown_dir)
            ),
            "node_runtime": showdown_node_runtime_identity(self.runtime.showdown_dir),
            "showdown_endpoint": (
                f"http://{self.runtime.showdown_host}:{self.runtime.showdown_port}"
            ),
            "showdown_server": _showdown_server_identity(
                self.runtime.showdown_dir,
                host=self.runtime.showdown_host,
                port=self.runtime.showdown_port,
            ),
            "ollama_endpoint_mode": ollama_endpoint_mode(),
            "python_runtime": python_runtime,
            "installed_distributions": installed_distributions,
            "process_environment": {
                name: os.environ.get(name) for name in REGISTERED_PROCESS_ENVIRONMENT
            },
        }

    def _validate_environment(self, observed: Mapping[str, Any]) -> None:
        expected = {
            "prompt_contract_hash": self.prompt_contract_hash,
            "implementation_contract_hash": self.implementation_contract_hash,
            "pokemon_showdown_commit": self.expected_showdown_commit,
            "pokemon_showdown_runtime_sha256": (self.expected_showdown_runtime_sha256),
            "node_runtime": self.expected_node_runtime,
            "showdown_endpoint": (
                f"http://{self.runtime.showdown_host}:{self.runtime.showdown_port}"
            ),
            "ollama_endpoint_mode": "local_client",
            "process_environment": REGISTERED_PROCESS_ENVIRONMENT,
        }
        if any(observed.get(key) != value for key, value in expected.items()):
            raise ProtocolIdentityError(
                "L1/L2/L3 runtime drift: "
                f"observed={dict(observed)!r}, expected={expected!r}"
            )
        python_runtime = observed.get("python_runtime")
        if (
            not isinstance(python_runtime, Mapping)
            or set(python_runtime)
            != {"executable", "implementation", "version", "cache_tag"}
            or python_runtime.get("executable")
            != str(Path(self.runtime.python).resolve())
            or not isinstance(python_runtime.get("implementation"), str)
            or not isinstance(python_runtime.get("cache_tag"), str)
            or not isinstance(python_runtime.get("version"), list)
            or len(python_runtime["version"]) != 5
            or any(
                not isinstance(value, int) for value in python_runtime["version"][:3]
            )
        ):
            raise ProtocolIdentityError("the Python runtime identity is invalid")
        distributions = observed.get("installed_distributions")
        if (
            not isinstance(distributions, list)
            or not distributions
            or distributions != sorted(set(distributions))
            or any(
                not isinstance(value, str)
                or re.fullmatch(r"[a-z0-9][a-z0-9-]*==[^=\s]+", value) is None
                for value in distributions
            )
        ):
            raise ProtocolIdentityError("installed distribution identity is invalid")
        server = observed.get("showdown_server")
        if (
            not isinstance(server, Mapping)
            or server.get("cwd") != str(self.runtime.showdown_dir.resolve())
            or server.get("endpoint") != expected["showdown_endpoint"]
            or server.get("executable") != self.expected_node_runtime["node_executable"]
            or server.get("node_environment")
            != {"NODE_OPTIONS": None, "NODE_PATH": None}
            or not isinstance(server.get("pid"), int)
            or not isinstance(server.get("started_ns"), int)
            or not isinstance(server.get("command"), list)
            or len(server["command"]) != 5
            or server["command"][1:]
            != [
                "pokemon-showdown",
                "start",
                "--skip-build",
                "--no-security",
            ]
        ):
            raise ProtocolIdentityError("the live Showdown server identity differs")

    def _validate_frozen_inputs(self) -> None:
        validate_schedule(self.schedule)
        rebuilt = build_agenticsts_schedule(
            self.manifest_values["train"],
            self.manifest_values["dev"],
            self.manifest_values["holdout"],
        )
        if self.schedule != rebuilt:
            raise ProtocolIdentityError(
                "frozen schedule differs from manifest-derived order"
            )
        if self.p0.experience_index != 0:
            raise ProtocolIdentityError("P0 must be an experience-index 0 root")
        if self.p0.audit.get("battle_format") not in (None, self.runtime.battle_format):
            raise ProtocolIdentityError("P0 battle format differs from protocol")
        self._validate_prior_protection()
        fingerprints: list[str] = []
        for split, manifest in self.manifest_values.items():
            _validate_v3_manifest_structure(manifest, split, self.runtime.battle_format)
            if manifest.get("split") != split:
                raise ProtocolIdentityError(f"{split} manifest split differs")
            if manifest.get("battle_format") != self.runtime.battle_format:
                raise ProtocolIdentityError(f"{split} battle format differs")
            if _normalise_hash(manifest.get("protected_ledger_sha256")) != sha256_file(
                self.prior_ledger_path
            ):
                raise ProtocolIdentityError(
                    f"{split} manifest protected-ledger digest differs"
                )
            for role in ("player", "opponent"):
                for team in (manifest.get(role) or {}).get("teams", ()):
                    fingerprint = _normalise_hash(team.get("packed_sha256"))
                    if not fingerprint:
                        raise ProtocolIdentityError(
                            "manifest team fingerprint is missing"
                        )
                    fingerprints.append(fingerprint)
        if len(fingerprints) != len(set(fingerprints)):
            raise ProtocolIdentityError(
                "exact team fingerprint overlaps across roles or frozen splits"
            )
        self._validate_pool_and_legality()

    def _validate_prior_protection(self) -> None:
        """Bind prior-team exclusions to this exact audited P0 and dynamic-v2."""

        ledger = self.prior_ledger_value
        if ledger.get("schema") != "pokechamp-protected-team-ledger-v1":
            raise ProtocolIdentityError("prior protected ledger schema differs")
        sources = ledger.get("sources")
        if not isinstance(sources, list):
            raise ProtocolIdentityError("prior protected ledger sources are missing")
        p0_sources = [
            source
            for source in sources
            if isinstance(source, Mapping)
            and source.get("kind") == "p0_team_provenance_audit"
        ]
        if len(p0_sources) != 1:
            raise ProtocolIdentityError(
                "prior ledger must contain exactly one P0 provenance audit"
            )
        p0_source = p0_sources[0]
        expected_audit_hash = sha256_bytes(canonical_json_bytes(self.p0.audit))
        if (
            p0_source.get("status") != "no_team_derived_active_records"
            or _normalise_hash(p0_source.get("audit_content_sha256"))
            != expected_audit_hash
        ):
            raise ProtocolIdentityError(
                "prior ledger P0 provenance audit differs from admitted P0"
            )
        dynamic_sources = [
            source
            for source in sources
            if isinstance(source, Mapping)
            and source.get("kind") == "fixed_team_manifest"
            and source.get("name") == DYNAMIC_V2_MANIFEST_NAME
        ]
        if len(dynamic_sources) != 1:
            raise ProtocolIdentityError(
                "prior ledger must bind the existing dynamic-v2 manifest"
            )
        dynamic_source = dynamic_sources[0]
        dynamic_hashes = dynamic_source.get("protected_packed_sha256")
        protected_hashes = {
            _normalise_hash(value)
            for value in ledger.get("protected_packed_sha256", ())
        }
        if (
            _normalise_hash(dynamic_source.get("manifest_sha256"))
            != _normalise_hash(DYNAMIC_V2_MANIFEST_SHA256)
            or dynamic_source.get("protected_team_count") != DYNAMIC_V2_TEAM_COUNT
            or not isinstance(dynamic_hashes, list)
            or len(dynamic_hashes) != DYNAMIC_V2_TEAM_COUNT
            or len({_normalise_hash(value) for value in dynamic_hashes})
            != DYNAMIC_V2_TEAM_COUNT
            or {_normalise_hash(value) for value in dynamic_hashes}
            != {_normalise_hash(value) for value in DYNAMIC_V2_PACKED_SHA256}
            or _normalise_hash(dynamic_source.get("protected_packed_set_sha256"))
            != _normalise_hash(DYNAMIC_V2_PACKED_SET_SHA256)
            or _normalise_hash(packed_hash_set_sha256(dynamic_hashes))
            != _normalise_hash(DYNAMIC_V2_PACKED_SET_SHA256)
            or not {_normalise_hash(value) for value in dynamic_hashes}.issubset(
                protected_hashes
            )
        ):
            raise ProtocolIdentityError("dynamic-v2 protection evidence is invalid")

    def _validate_pool_and_legality(self) -> None:
        """Bind every selected manifest row to the frozen pool and validator."""

        if not self.pool_ledger_records:
            raise ProtocolIdentityError("frozen team pool ledger is empty")
        by_index: dict[int, Mapping[str, Any]] = {}
        packed_hashes: set[str] = set()
        file_hashes: set[str] = set()
        for record in self.pool_ledger_records:
            if set(record) != {
                "pool_index",
                "path",
                "file_sha256",
                "packed_sha256",
                "dynamic_score",
                "dynamic_detail",
                "quintile",
            }:
                raise ProtocolIdentityError("pool ledger record contract differs")
            index = record.get("pool_index")
            if not isinstance(index, int) or isinstance(index, bool) or index < 0:
                raise ProtocolIdentityError("pool ledger index is invalid")
            if index in by_index:
                raise ProtocolIdentityError("pool ledger index is duplicated")
            packed = _normalise_hash(record.get("packed_sha256"))
            file_hash = _normalise_hash(record.get("file_sha256"))
            if len(packed) != 64 or len(file_hash) != 64:
                raise ProtocolIdentityError("pool ledger team digest is invalid")
            path = record.get("path")
            score = record.get("dynamic_score")
            if (
                not isinstance(path, str)
                or not path
                or path.startswith("/")
                or "\\" in path
                or posixpath.normpath(path) != path
                or path == ".."
                or path.startswith("../")
                or not isinstance(score, (int, float))
                or isinstance(score, bool)
                or not math.isfinite(float(score))
                or not isinstance(record.get("dynamic_detail"), Mapping)
                or isinstance(record.get("quintile"), bool)
                or record.get("quintile") not in range(1, 6)
            ):
                raise ProtocolIdentityError("pool ledger record value is invalid")
            if packed in packed_hashes or file_hash in file_hashes:
                raise ProtocolIdentityError("pool ledger team identity is duplicated")
            by_index[index] = record
            packed_hashes.add(packed)
            file_hashes.add(file_hash)

        selected: set[str] = set()
        dataset_identity: tuple[Any, ...] | None = None
        for split, manifest in self.manifest_values.items():
            dataset = manifest.get("dataset")
            if not isinstance(dataset, Mapping):
                raise ProtocolIdentityError(f"{split} manifest dataset is missing")
            identity = (
                dataset.get("set"),
                dataset.get("revision"),
                dataset.get("pool_size"),
                _normalise_hash(dataset.get("pool_ledger_sha256")),
            )
            if dataset_identity is None:
                dataset_identity = identity
            elif identity != dataset_identity:
                raise ProtocolIdentityError("split dataset identities differ")
            if identity[2] != len(by_index):
                raise ProtocolIdentityError("pool ledger size differs from manifests")
            if identity[3] != self.frozen_artifact_hashes["pool_ledger"]:
                raise ProtocolIdentityError("pool ledger digest differs from manifests")
            for role in ("player", "opponent"):
                for team in (manifest.get(role) or {}).get("teams", ()):
                    index = team.get("pool_index")
                    source = by_index.get(index)
                    if source is None:
                        raise ProtocolIdentityError("selected team is absent from pool")
                    for field in (
                        "path",
                        "file_sha256",
                        "packed_sha256",
                        "dynamic_score",
                        "quintile",
                    ):
                        left = source.get(field)
                        right = team.get(field)
                        if field.endswith("sha256"):
                            left, right = _normalise_hash(left), _normalise_hash(right)
                        if left != right:
                            raise ProtocolIdentityError(
                                f"selected {role} team differs from pool field {field}"
                            )
                    selected.add(_normalise_hash(team.get("packed_sha256")))

        if (
            dataset_identity is None
            or dataset_identity[0] != "modern_replays"
            or dataset_identity[1] != f"v3@sha256:{dataset_identity[3]}"
        ):
            raise ProtocolIdentityError(
                "registered pilot requires a pinned modern_replays dataset"
            )
        self.dataset_identity = dataset_identity
        protected = {
            _normalise_hash(value)
            for value in self.prior_ledger_value.get("protected_packed_sha256", ())
        }
        if selected & protected:
            raise ProtocolIdentityError(
                "a frozen TRAIN/DEV/HOLDOUT team overlaps prior protected data"
            )

        legality = self.showdown_legality
        if (
            legality.get("schema") != "pokechamp-showdown-legality-v1"
            or legality.get("status") != "passed"
            or legality.get("validator") != "vendored-pokemon-showdown-validate-team"
            or legality.get("battle_format") != self.runtime.battle_format
            or legality.get("pokemon_showdown_commit") != self.expected_showdown_commit
            or _normalise_hash(legality.get("pokemon_showdown_runtime_sha256"))
            != self.expected_showdown_runtime_sha256
            or _validated_node_runtime(legality.get("node_runtime"))
            != self.expected_node_runtime
            or len(self.expected_showdown_runtime_sha256) != 64
        ):
            raise ProtocolIdentityError("Showdown legality admission did not pass")
        legality_rows = legality.get("teams")
        if not isinstance(legality_rows, Mapping):
            raise ProtocolIdentityError("Showdown legality team rows are missing")
        normalized_rows = {
            _normalise_hash(digest): value for digest, value in legality_rows.items()
        }
        if (
            len(normalized_rows) != len(legality_rows)
            or set(normalized_rows) != selected
            or len(selected) != 130
        ):
            raise ProtocolIdentityError(
                "Showdown legality rows do not equal all 130 selected teams"
            )
        if any(
            not isinstance(value, Mapping) or value.get("valid") is not True
            for value in normalized_rows.values()
        ):
            raise ProtocolIdentityError("Showdown rejected a selected team")

    def _validate_artifact_manifest(self) -> None:
        """Verify the freeze manifest descriptors and their exact source files."""

        value = self.frozen_artifact_manifest
        freeze_contract = value.get("freeze_contract")
        if (
            value.get("schema") != "pokechamp-agenticsts-frozen-data-v1"
            or value.get("immutable") is not True
            or value.get("battle_format") != self.runtime.battle_format
            or value.get("seed") != 20260714
            or value.get("set") != self.dataset_identity[0]
            or value.get("dataset_revision") != self.dataset_identity[1]
            or value.get("requested_dataset_revision") != "v3"
            or value.get("pool_size") != self.dataset_identity[2]
            or value.get("selected_unique_team_count") != 130
            or value.get("schedule_jobs") != 326
            or value.get("showdown_validation") != "passed"
            or value.get("showdown_build") != "node build"
            or value.get("pokemon_showdown_commit") != self.expected_showdown_commit
            or _normalise_hash(value.get("pokemon_showdown_runtime_sha256"))
            != self.expected_showdown_runtime_sha256
            or _validated_node_runtime(value.get("node_runtime"))
            != self.expected_node_runtime
            or not isinstance(freeze_contract, Mapping)
            or freeze_contract.get("files") != list(FREEZE_CONTRACT_FILES)
            or _normalise_hash(freeze_contract.get("sha256"))
            != _source_contract_hash(self.runtime.project_root, FREEZE_CONTRACT_FILES)
        ):
            raise ProtocolIdentityError("frozen artifact manifest contract differs")
        assert self.authoring_ledger_path is not None
        expected = {
            "pool_ledger.jsonl": self.frozen_artifacts.pool_ledger,
            "protected_ledger.json": self.prior_ledger_path,
            "authoring_protected_ledger.json": self.authoring_ledger_path,
            "showdown_legality.json": self.frozen_artifacts.showdown_legality,
            "train.manifest.json": self.manifests.train,
            "dev.manifest.json": self.manifests.dev,
            "holdout.manifest.json": self.manifests.holdout,
            "schedule.json": self.schedule_path,
        }
        descriptors = value.get("artifacts")
        if not isinstance(descriptors, Mapping) or set(descriptors) != set(expected):
            raise ProtocolIdentityError("frozen artifact descriptor set differs")
        for name, path in expected.items():
            descriptor = descriptors.get(name)
            if not isinstance(descriptor, Mapping):
                raise ProtocolIdentityError(f"frozen descriptor is missing: {name}")
            if (
                _normalise_hash(descriptor.get("sha256")) != sha256_file(path)
                or descriptor.get("bytes") != path.stat().st_size
            ):
                raise ProtocolIdentityError(f"frozen descriptor differs: {name}")

    def _validate_train_protection(self) -> None:
        train_path = self.manifests.train
        manifest_hash = f"sha256:{self.manifest_hashes['train']}"
        for job in self.schedule["jobs"]:
            if job["phase"] != "train":
                continue
            assignment = Assignment(
                assignment_id=job["job_id"],
                lineage_id=f"lineage-{job['lineage']}",
                experience_index=job["experience_index"],
                pairing_id=job["matchup_id"],
                team_offset=job["matchup_index"],
                seed=job["lineage_seed"],
                parent_hash=self.p0.snapshot_hash,
                split="train",
                player_team_fingerprint=job["player_packed_sha256"],
                opponent_team_fingerprint=job["opponent_packed_sha256"],
                manifest_path=str(train_path),
                manifest_hash=manifest_hash,
            )
            try:
                self.protected_ledger.assert_training_assignment(assignment)
            except ValueError as exc:
                raise ProtocolIdentityError(
                    "TRAIN overlaps prior/P0/DEV/HOLDOUT authoring protection"
                ) from exc

    def _build_protocol_identity(self) -> dict[str, Any]:
        return {
            "schema": PROTOCOL_SCHEMA,
            "immutable": True,
            "schedule_sha256": sha256_bytes(canonical_json_bytes(self.schedule)),
            "schedule_file_sha256": self.schedule_file_hash,
            "schedule_path": str(self.schedule_path),
            "schedule_total_jobs": 326,
            "manifest_paths": {
                split: str(path) for split, path in self.manifests.as_dict().items()
            },
            "manifest_sha256": dict(self.manifest_hashes),
            "frozen_artifacts": {
                label: {
                    "path": str(path),
                    "sha256": self.frozen_artifact_hashes[label],
                }
                for label, path in self.frozen_artifacts.as_dict().items()
            },
            "p0_hash": self.p0.snapshot_hash,
            "p0_admission": dict(self.p0_admission),
            "snapshot_root": str(self.snapshots.root.resolve()),
            "prior_protected_ledger_sha256": self.prior_ledger_file_hash,
            "authoring_protected_ledger_file_sha256": (self.authoring_ledger_file_hash),
            "authoring_protected_ledger_sha256": sha256_bytes(
                canonical_json_bytes(self.authoring_ledger_value)
            ),
            "environment": dict(self.environment_pin),
            "implementation_contract": {
                "sha256": self.implementation_contract_hash,
                "files": list(self.implementation_contract_files),
            },
            "runtime": self.runtime.to_dict(),
            "evolution_root": str((self.root / "evolution").resolve()),
            "reliability_contract": {
                "exp075_n1_processes": 1,
                "exp075_n10_continuous_processes": 1,
                "hydrated_schedule_rows": 11,
                "max_pre_action_retries": 3,
            },
        }

    @property
    def normalized_path(self) -> Path:
        return self.root / "results.normalized.jsonl"

    def _job_dir(self, job: Mapping[str, Any]) -> Path:
        return self.root / "jobs" / str(job["job_id"])

    def _ref_path(self, alias: str) -> Path:
        return self.root / "refs" / f"{_safe_component(alias)}.json"

    def _write_ref(self, alias: str, snapshot: Snapshot) -> None:
        _write_or_verify_json(
            self._ref_path(alias),
            {
                "alias": alias,
                "snapshot_hash": snapshot.snapshot_hash,
                "experience_index": snapshot.experience_index,
                "parent_hash": snapshot.parent_hash,
            },
        )

    def _resolve_ref(self, alias: str, *, materialize: bool = True) -> Snapshot:
        if alias == "P0":
            return self.p0
        path = self._ref_path(alias)
        if not path.exists() and materialize and alias.endswith(("-l4", "-l5")):
            base_alias = alias.rsplit("-", 1)[0]
            base = self._resolve_ref(base_alias)
            arm = "M2" if alias.endswith("-l4") else "M3"
            derived = self.snapshots.derive_arm_snapshot(
                self.p0.snapshot_hash, base.snapshot_hash, arm
            )
            self._write_ref(alias, derived)
        if not path.exists():
            raise ProtocolIdentityError(f"snapshot ref is unresolved: {alias}")
        value = _mapping(path)
        if value.get("alias") != alias:
            raise ProtocolIdentityError(f"snapshot ref alias differs: {alias}")
        snapshot = self.snapshots.open(str(value.get("snapshot_hash", "")))
        if (
            value.get("experience_index") != snapshot.experience_index
            or value.get("parent_hash") != snapshot.parent_hash
        ):
            raise ProtocolIdentityError(f"snapshot ref metadata differs: {alias}")
        return snapshot

    @staticmethod
    def _snapshot_ref_for_job(job: Mapping[str, Any]) -> str:
        if job["phase"] == "train":
            return str(job["parent_snapshot"])
        return str(job["memory_snapshot"])

    @staticmethod
    def _experience_for_job(job: Mapping[str, Any]) -> int:
        value = job.get("experience_index")
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ProtocolIdentityError("schedule memory experience index is invalid")
        return value

    def _context(
        self, job: Mapping[str, Any], *, materialize: bool = True
    ) -> JobContext:
        alias = self._snapshot_ref_for_job(job)
        if materialize:
            snapshot_hash = self._resolve_ref(alias).snapshot_hash
        elif alias == "P0":
            snapshot_hash = self.p0.snapshot_hash
        else:
            path = self._ref_path(alias)
            snapshot_hash = (
                str(_mapping(path)["snapshot_hash"]) if path.exists() else f"@{alias}"
            )
        directory = self._job_dir(job)
        manifest_split = (
            "train" if job["phase"] in {"reliability", "train"} else str(job["phase"])
        )
        return JobContext(
            job=dict(job),
            job_dir=directory,
            manifest_path=self.manifests.path_for_phase(str(job["phase"])),
            manifest_hash=f"sha256:{self.manifest_hashes[manifest_split]}",
            snapshot_hash=snapshot_hash,
            experience_index=self._experience_for_job(job),
            result_path=directory / "battle-result.json",
            lifecycle_path=directory / "battle-lifecycle.jsonl",
            log_dir=directory / "battle",
        )

    def _assignment(self, context: JobContext) -> Assignment:
        job = context.job
        if job["phase"] != "train":
            raise ProtocolIdentityError("only TRAIN jobs have evolution assignments")
        return Assignment(
            assignment_id=str(job["job_id"]),
            lineage_id=f"lineage-{job['lineage']}",
            experience_index=int(job["experience_index"]),
            pairing_id=str(job["matchup_id"]),
            team_offset=int(job["matchup_index"]),
            seed=int(job["lineage_seed"]),
            parent_hash=context.snapshot_hash,
            split="train",
            player_team_fingerprint=str(job["player_packed_sha256"]),
            opponent_team_fingerprint=str(job["opponent_packed_sha256"]),
            manifest_path=str(context.manifest_path),
            manifest_hash=context.manifest_hash,
            metadata={
                "schedule_index": job["schedule_index"],
                "schedule_sha256": self.protocol_identity["schedule_sha256"],
                "protocol_sha256": self.protocol_hash,
                "gameplay_backend": self.runtime.player_backend,
                "gameplay_model_version": self.runtime.player_model_version,
                "gameplay_temperature": self.runtime.temperature,
                "gameplay_prompt_hash": self.prompt_contract_hash,
                "author_backend": self.runtime.author_backend,
                "author_model_version": self.runtime.author_model_version,
                "author_temperature": self.runtime.author_temperature,
                "author_prompt_hash": self.runtime.author_prompt_hash,
            },
        )

    def _verify_manifest_state(self) -> None:
        frozen_files = (
            (self.schedule_path, self.schedule_file_hash, "schedule"),
            (
                self.prior_ledger_path,
                self.prior_ledger_file_hash,
                "prior protected ledger",
            ),
            (
                self.frozen_artifacts.pool_ledger,
                self.frozen_artifact_hashes["pool_ledger"],
                "pool ledger",
            ),
            (
                self.frozen_artifacts.showdown_legality,
                self.frozen_artifact_hashes["showdown_legality"],
                "Showdown legality",
            ),
            (
                self.frozen_artifacts.artifact_manifest,
                self.frozen_artifact_hashes["artifact_manifest"],
                "frozen artifact manifest",
            ),
        )
        for path, expected, label in frozen_files:
            _require_regular_file(path, label)
            if sha256_file(path) != expected:
                raise ProtocolIdentityError(f"frozen {label} changed during run")
        if self.authoring_ledger_path is not None:
            _require_regular_file(
                self.authoring_ledger_path, "authoring protected ledger"
            )
            if (
                sha256_file(self.authoring_ledger_path)
                != self.authoring_ledger_file_hash
            ):
                raise ProtocolIdentityError(
                    "frozen authoring protected ledger changed during run"
                )
        if any(
            sha256_file(path) != self.manifest_hashes[split]
            for split, path in self.manifests.as_dict().items()
        ):
            raise ProtocolIdentityError("frozen split manifest changed during run")

    def _verify_runtime_state(self) -> None:
        observed = dict(self.environment_probe())
        self._validate_environment(observed)
        if observed != self.environment_pin:
            raise ProtocolIdentityError("runtime/server environment changed during run")
        self._verify_manifest_state()
        self.snapshots.open(self.p0.snapshot_hash)

    def _verify_envelope_provenance(self, envelope: Mapping[str, Any]) -> None:
        config = envelope.get("config")
        provenance = envelope.get("provenance")
        if not isinstance(config, Mapping) or not isinstance(provenance, Mapping):
            raise JobExecutionError("runner provenance/config is missing")
        expected_config = {
            "backend": self.runtime.player_backend,
            "player_name": self.runtime.player_name,
            "opponent_name": self.runtime.opponent_name,
            "algorithm": self.runtime.player_prompt_algo,
            "temperature": self.runtime.temperature,
            "max_tokens": self.runtime.player_max_tokens,
            "max_tool_calls": self.runtime.max_tool_calls,
            "enable_llm_lead_selection": self.runtime.enable_llm_lead_selection,
            # Every registered arm is shadow/read_only and lead selection is
            # mandatory, so preview retrieval/telemetry must be enabled.
            "preview_memory_enabled": True,
            "battle_format": self.runtime.battle_format,
            "showdown_endpoint": (
                f"http://{self.runtime.showdown_host}:{self.runtime.showdown_port}"
            ),
            "llm_endpoint_mode": "local_client",
            "prompt_contract_hash": self.prompt_contract_hash,
        }
        if any(config.get(key) != value for key, value in expected_config.items()):
            raise JobExecutionError("runner gameplay configuration/provenance drift")
        expected_provenance = {
            "model": self.runtime.player_backend,
            "model_version": self.runtime.player_model_version,
            "temperature": self.runtime.temperature,
            "prompt_algo": self.runtime.player_prompt_algo,
            "prompt_hash": self.prompt_contract_hash,
        }
        if any(
            provenance.get(key) != value for key, value in expected_provenance.items()
        ):
            raise JobExecutionError("runner envelope provenance differs from protocol")

    @staticmethod
    def _verify_frozen_artifact_paths(
        context: JobContext, envelope: Mapping[str, Any]
    ) -> None:
        artifacts = envelope.get("artifacts")
        if not isinstance(artifacts, Mapping):
            raise JobExecutionError("runner artifacts are missing")
        base = (
            context.job_dir / "hydrated-artifacts"
            if context.job.get("stage") == "exp075_n10"
            else context.log_dir
        )
        if Path(str(artifacts.get("log_dir", ""))).resolve() != base.resolve():
            raise JobExecutionError("runner artifact log directory differs")
        expected = {
            "decisions_jsonl": base / "memory" / "decisions.jsonl",
            "terminal_jsonl": base / "memory" / "terminal.jsonl",
            "langgraph_llm_log": base / "langgraph_llm_log.jsonl",
            "langgraph_tool_log": base / "langgraph_tool_log.jsonl",
            "preview_llm_log": base / "preview_llm_log.jsonl",
        }
        for label, expected_path in expected.items():
            descriptor = artifacts.get(label)
            if not isinstance(descriptor, Mapping):
                raise JobExecutionError(f"runner {label} descriptor is missing")
            raw_path = descriptor.get("path")
            if not isinstance(raw_path, str) or not raw_path:
                raise JobExecutionError(f"runner {label} path is missing")
            if Path(raw_path).resolve() != expected_path.resolve():
                raise JobExecutionError(f"runner {label} path escapes job log")

    def _completion_path(self, job: Mapping[str, Any]) -> Path:
        return self._job_dir(job) / "completion.json"

    def _load_completed_row(self, job: Mapping[str, Any]) -> dict[str, Any] | None:
        completion_path = self._completion_path(job)
        if not completion_path.exists():
            return None
        completion = _mapping(completion_path)
        if completion.get("schema") != COMPLETION_SCHEMA:
            raise ProtocolIdentityError("unknown job completion schema")
        if (
            completion.get("job_id") != job["job_id"]
            or completion.get("schedule_index") != job["schedule_index"]
            or completion.get("protocol_sha256") != self.protocol_hash
            or completion.get("snapshot_ref") != self._snapshot_ref_for_job(job)
            or completion.get("experience_index") != self._experience_for_job(job)
        ):
            raise ProtocolIdentityError("job completion identity differs")
        row_path = self._job_dir(job) / "normalized.json"
        envelope_path = self._job_dir(job) / "envelope.json"
        if not row_path.is_file() or not envelope_path.is_file():
            raise ProtocolIdentityError("completed job artifacts are missing")
        if completion.get("normalized_sha256") != sha256_file(
            row_path
        ) or completion.get("envelope_sha256") != sha256_file(envelope_path):
            raise ProtocolIdentityError("completed job artifact digest differs")
        row = read_json(row_path)
        if not isinstance(row, dict) or row.get("job_id") != job["job_id"]:
            raise ProtocolIdentityError("completed normalized row differs")
        envelope = read_json(envelope_path)
        if not isinstance(envelope, Mapping):
            raise ProtocolIdentityError("completed runner envelope is not an object")
        self._verify_envelope_provenance(envelope)
        snapshot_hash = completion.get("snapshot_hash")
        if not isinstance(snapshot_hash, str) or not snapshot_hash:
            raise ProtocolIdentityError("completed job snapshot hash is missing")
        self.snapshots.open(snapshot_hash)
        if job["phase"] == "train":
            child_hash = completion.get("child_hash")
            if not isinstance(child_hash, str) or not child_hash:
                raise ProtocolIdentityError("completed TRAIN child hash is missing")
            child = self.snapshots.open(child_hash)
            if (
                child.parent_hash != snapshot_hash
                or child.experience_index != job["experience_index"]
                or child.manifest.get("lineage_id") != f"lineage-{job['lineage']}"
                or child.manifest.get("assignment_id") != job["job_id"]
            ):
                raise ProtocolIdentityError(
                    "completed TRAIN child lineage/parent identity differs"
                )
        elif completion.get("child_hash") is not None:
            raise ProtocolIdentityError("frozen evaluation job published a child")
        normalized_job = dict(job)
        normalized_job["expected_memory_snapshot_hash"] = snapshot_hash
        reconstructed = self.normalizer(normalized_job, envelope)
        postrun = envelope.get("postrun")
        if isinstance(postrun, Mapping):
            for field in (
                "trigger_precision",
                "trigger_precision_numerator",
                "trigger_precision_denominator",
                "candidate_disposition",
                "candidate_dispositions",
            ):
                if field in postrun:
                    reconstructed[field] = postrun[field]
        if reconstructed != row:
            raise ProtocolIdentityError(
                "completed normalized row no longer matches source telemetry"
            )
        return row

    def _completed_prefix(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        missing_seen = False
        resolved_snapshots = {"P0": self.p0.snapshot_hash}
        for job in self.schedule["jobs"]:
            row = self._load_completed_row(job)
            if row is None:
                missing_seen = True
                continue
            if missing_seen:
                raise ProtocolIdentityError(
                    "completed jobs do not form a schedule prefix"
                )
            alias = self._snapshot_ref_for_job(job)
            if alias.endswith(("-l4", "-l5")) and alias not in resolved_snapshots:
                base_alias, suffix = alias.rsplit("-", 1)
                evolved_hash = resolved_snapshots.get(base_alias)
                if evolved_hash is None:
                    raise ProtocolIdentityError(
                        "completed derived-arm source snapshot is unresolved"
                    )
                arm = "M2" if suffix == "l4" else "M3"
                resolved_snapshots[alias] = self.snapshots.derive_arm_snapshot(
                    self.p0.snapshot_hash, evolved_hash, arm
                ).snapshot_hash
            expected_snapshot = resolved_snapshots.get(alias)
            completion = _mapping(self._completion_path(job))
            if (
                expected_snapshot is None
                or completion.get("snapshot_hash") != expected_snapshot
            ):
                raise ProtocolIdentityError(
                    "completed job does not follow the frozen snapshot chain"
                )
            if job["phase"] == "train":
                child_hash = str(completion.get("child_hash", ""))
                resolved_snapshots[str(job["child_snapshot"])] = child_hash
            rows.append(row)
        return rows

    def _rewrite_normalized(self, rows: Sequence[Mapping[str, Any]]) -> None:
        raw = b"".join(canonical_json_bytes(row, newline=True) for row in rows)
        atomic_write_bytes(self.normalized_path, raw)

    def _commit_job(
        self,
        context: JobContext,
        execution: JobExecution,
        *,
        assignment: Assignment | None = None,
    ) -> dict[str, Any]:
        job = dict(context.job)
        existing = self._load_completed_row(job)
        if existing is not None:
            return existing
        envelope = copy.deepcopy(dict(execution.envelope))
        if job["phase"] == "train":
            if assignment is None or execution.child_hash is None:
                raise JobExecutionError("TRAIN execution did not publish a child")
            postrun = execution.postrun
            if not isinstance(postrun, Mapping) or any(
                field not in postrun for field in _AUTHORING_COUNTERS
            ):
                raise JobExecutionError("TRAIN postrun audit is incomplete")
            envelope["postrun"] = dict(postrun)
        else:
            self._verify_frozen_artifact_paths(context, envelope)
        self._verify_envelope_provenance(envelope)
        config = envelope.get("config")
        if not isinstance(config, Mapping):
            raise JobExecutionError("runner config is missing")
        try:
            configured_manifest = Path(str(config.get("team_manifest", ""))).resolve(
                strict=True
            )
        except (OSError, RuntimeError) as exc:
            raise JobExecutionError("runner team manifest path is invalid") from exc
        if configured_manifest != context.manifest_path.resolve(strict=True):
            raise JobExecutionError("runner used a different team manifest")
        if _normalise_hash(config.get("team_manifest_hash")) != _normalise_hash(
            context.manifest_hash
        ):
            raise JobExecutionError("runner team manifest digest differs")
        if _normalise_hash(config.get("memory_snapshot")) != _normalise_hash(
            context.snapshot_hash
        ):
            raise JobExecutionError("runner requested a different memory snapshot")
        try:
            configured_store = Path(str(config.get("memory_store", ""))).resolve(
                strict=True
            )
        except (OSError, RuntimeError) as exc:
            raise JobExecutionError("runner memory store path is invalid") from exc
        if configured_store != self.snapshots.root.resolve(strict=True):
            raise JobExecutionError("runner used a different snapshot repository")
        job["expected_memory_snapshot_hash"] = context.snapshot_hash
        row = self.normalizer(job, envelope)
        if row.get("memory_snapshot_hash") != context.snapshot_hash:
            raise JobExecutionError("runner resolved a different memory snapshot")
        if job["phase"] == "train" and isinstance(execution.postrun, Mapping):
            for field in (
                "trigger_precision",
                "trigger_precision_numerator",
                "trigger_precision_denominator",
                "candidate_disposition",
                "candidate_dispositions",
            ):
                if field in execution.postrun:
                    row[field] = execution.postrun[field]
        if row.get("finished") is not True or row.get("outcome") not in {
            "win",
            "loss",
            "tie",
        }:
            raise JobExecutionError("scheduled battle has no terminal outcome")
        if row.get("team_mismatch_count") != 0:
            raise JobExecutionError("scheduled battle team identity differs")
        if row.get("protected_split_violations") != 0:
            raise JobExecutionError("scheduled battle violated split protection")
        if row.get("store_mutation_count") != 0:
            raise JobExecutionError("frozen gameplay store mutated")
        if row.get("memory_store_hash_start") != row.get("memory_store_hash_end"):
            raise JobExecutionError("frozen gameplay store start/end hashes differ")
        directory = context.job_dir
        directory.mkdir(parents=True, exist_ok=True)
        envelope_path = directory / "envelope.json"
        normalized_path = directory / "normalized.json"
        _write_or_verify_json(envelope_path, envelope)
        _write_or_verify_json(normalized_path, row)
        completion = {
            "schema": COMPLETION_SCHEMA,
            "job_id": job["job_id"],
            "schedule_index": job["schedule_index"],
            "protocol_sha256": self.protocol_hash,
            "snapshot_ref": self._snapshot_ref_for_job(job),
            "snapshot_hash": context.snapshot_hash,
            "experience_index": context.experience_index,
            "envelope_sha256": sha256_file(envelope_path),
            "normalized_sha256": sha256_file(normalized_path),
            "child_hash": execution.child_hash,
        }
        _write_or_verify_json(self._completion_path(job), completion)
        return row

    @staticmethod
    def _gate0_row_failures(row: Mapping[str, Any]) -> list[str]:
        failures: list[str] = []
        if row.get("finished") is not True:
            failures.append("unresolved")
        for field in HARD_FAILURE_FIELDS:
            if row.get(field) != 0:
                failures.append(field)
        for field in (
            "json_parse_failures",
            "action_fallbacks",
            "graph_invocation_errors",
            "memory_retrieval_errors",
            "memory_telemetry_errors",
        ):
            if row.get(field) != 0:
                failures.append(field)
        if row.get("preview_status") != "llm_ok":
            failures.append("preview_parse_fail_fallback")
        if row.get("token_accounting_verified") is not True:
            failures.append("token_accounting_unverified")
        if row.get("preview_usage_complete") is not True:
            failures.append("preview_usage_incomplete")
        retry = row.get("preview_retry")
        if not isinstance(retry, Mapping):
            failures.append("preview_retry_missing")
            return failures
        required = (
            "first_response_empty",
            "retry_success",
            "retry_exhausted",
            "attempt_count",
            "empty_response_count",
            "final_response_empty",
            "cloud_gate_wait_seconds",
            "cloud_gate_hold_seconds",
        )
        if any(field not in retry for field in required):
            failures.append("preview_retry_shape")
        if retry.get("retry_exhausted") is not False:
            failures.append("preview_retry_exhausted")
        if retry.get("final_response_empty") is not False:
            failures.append("preview_final_empty")
        if (
            retry.get("first_response_empty") is True
            and retry.get("retry_success") is not True
        ):
            failures.append("preview_retry_not_recovered")
        if (
            retry.get("first_response_empty") is False
            and retry.get("retry_success") is not None
        ):
            failures.append("preview_retry_spurious_status")
        attempts = retry.get("attempt_count")
        retry_count = retry.get("retry_count")
        if (
            not isinstance(attempts, int)
            or isinstance(attempts, bool)
            or not 1 <= attempts <= 4
        ):
            failures.append("preview_attempt_count")
        if isinstance(retry_count, int) and isinstance(attempts, int):
            if attempts != retry_count + 1:
                failures.append("preview_attempt_accounting")
        if retry.get("retry_limit") != 3:
            failures.append("preview_retry_limit")
        if retry.get("cloud_gate_enabled") is not True:
            failures.append("preview_cloud_gate_disabled")
        if retry.get("cloud_gate_acquired") is not True:
            failures.append("preview_cloud_gate_not_acquired")
        if retry.get("cloud_gate_timed_out") is not False:
            failures.append("preview_cloud_gate_timeout")
        empty_count = retry.get("empty_response_count")
        if (
            not isinstance(empty_count, int)
            or isinstance(empty_count, bool)
            or not isinstance(retry_count, int)
            or empty_count != retry_count
        ):
            failures.append("preview_empty_response_accounting")
        if isinstance(retry_count, int) and retry.get("retry_attempted") is not (
            retry_count > 0
        ):
            failures.append("preview_retry_attempt_flag")
        if row.get("preview_llm_calls") != attempts:
            failures.append("preview_call_accounting")
        for field in ("cloud_gate_wait_seconds", "cloud_gate_hold_seconds"):
            value = retry.get(field)
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(float(value))
                or value < 0
            ):
                failures.append(field)
        return failures

    def _write_failure(self, job_ids: Sequence[str], exc: Exception) -> None:
        marker = self.root / "failure.json"
        value = {
            "schema": "pokechamp-agenticsts-protocol-failure-v1",
            "protocol_sha256": self.protocol_hash,
            "job_ids": list(job_ids),
            "error_type": type(exc).__name__,
            "detail": str(exc),
        }
        _write_or_verify_json(marker, value)

    def _prepare_run(self) -> list[dict[str, Any]]:
        self.root.mkdir(parents=True, exist_ok=True)
        _write_or_verify_json(self.root / "protocol.json", self.protocol_identity)
        _write_or_verify_json(
            self.root / "authoring-protected-ledger.json",
            self.authoring_ledger_value,
        )
        self._write_ref("P0", self.p0)
        if (self.root / "failure.json").exists():
            raise ProtocolError("protocol has a durable failure marker")
        self._verify_runtime_state()
        rows = self._completed_prefix()
        self._rewrite_normalized(rows)
        return rows

    def _gate0_status(self) -> Mapping[str, Any] | None:
        path = self.root / "gate0.json"
        return _mapping(path) if path.exists() else None

    def _run_gate0(self, rows: list[dict[str, Any]]) -> None:
        gate = self._gate0_status()
        if gate is not None:
            if gate.get("status") != "passed":
                raise Gate0Error("Gate 0 has a durable failed result")
            if len(rows) < 11:
                raise ProtocolIdentityError(
                    "Gate 0 passed before all 11 rows committed"
                )
            return
        jobs = self.schedule["jobs"][:11]
        try:
            if len(rows) < 1:
                context = self._context(jobs[0])
                self._verify_runtime_state()
                execution = self.frozen_executor.run(context)
                self._verify_runtime_state()
                rows.append(self._commit_job(context, execution))
                self._rewrite_normalized(rows)
            block_contexts = [self._context(job) for job in jobs[1:]]
            if len(rows) < 11:
                self._verify_runtime_state()
                executions = self.frozen_executor.run_reliability_block(block_contexts)
                if set(executions) != {job["job_id"] for job in jobs[1:]}:
                    raise Gate0Error("EXP-075 block did not hydrate all ten rows")
                self._verify_runtime_state()
                for context in block_contexts[len(rows) - 1 :]:
                    rows.append(
                        self._commit_job(
                            context, executions[str(context.job["job_id"])]
                        )
                    )
                    self._rewrite_normalized(rows)
            failures = {
                str(row["job_id"]): self._gate0_row_failures(row)
                for row in rows[:11]
                if self._gate0_row_failures(row)
            }
            if failures:
                raise Gate0Error(f"EXP-075 reliability failures: {failures}")
            _write_or_verify_json(
                self.root / "gate0.json",
                {
                    "schema": "pokechamp-agenticsts-gate0-v1",
                    "status": "passed",
                    "protocol_sha256": self.protocol_hash,
                    "schedule_rows": 11,
                    "live_processes": 2,
                    "n1_processes": 1,
                    "continuous_n10_processes": 1,
                },
            )
        except Exception as exc:
            marker = {
                "schema": "pokechamp-agenticsts-gate0-v1",
                "status": "failed",
                "protocol_sha256": self.protocol_hash,
                "error_type": type(exc).__name__,
                "detail": str(exc),
            }
            _write_or_verify_json(self.root / "gate0.json", marker)
            self._write_failure([job["job_id"] for job in jobs], exc)
            raise

    def _validate_train_child(
        self, context: JobContext, assignment: Assignment, execution: JobExecution
    ) -> Snapshot:
        if not execution.child_hash:
            raise JobExecutionError("TRAIN child hash is missing")
        child = self.snapshots.open(execution.child_hash)
        if (
            child.parent_hash != context.snapshot_hash
            or child.experience_index != assignment.experience_index
            or child.manifest.get("lineage_id") != assignment.lineage_id
            or child.manifest.get("assignment_id") != assignment.assignment_id
        ):
            raise JobExecutionError("TRAIN child lineage/parent identity differs")
        return child

    def _publish_train_ref(
        self, context: JobContext, assignment: Assignment, execution: JobExecution
    ) -> Snapshot:
        child = self._validate_train_child(context, assignment, execution)
        alias = str(context.job["child_snapshot"])
        self._write_ref(alias, child)
        if child.experience_index == 30:
            lineage = int(context.job["lineage"])
            for suffix, arm in (("l4", "M2"), ("l5", "M3")):
                derived = self.snapshots.derive_arm_snapshot(
                    self.p0.snapshot_hash, child.snapshot_hash, arm
                )
                self._write_ref(f"lineage-{lineage}:S30-{suffix}", derived)
        return child

    def _restore_refs_from_completions(self, rows: Sequence[Mapping[str, Any]]) -> None:
        jobs = self.schedule["jobs"]
        for row in rows:
            job = jobs[int(row["schedule_index"])]
            if job["phase"] != "train":
                continue
            completion = _mapping(self._completion_path(job))
            child_hash = completion.get("child_hash")
            if not isinstance(child_hash, str) or not child_hash:
                raise ProtocolIdentityError("completed TRAIN job has no child hash")
            child = self.snapshots.open(child_hash)
            self._write_ref(str(job["child_snapshot"]), child)
        for lineage in (1, 2, 3):
            alias = f"lineage-{lineage}:S30"
            if self._ref_path(alias).exists():
                s30 = self._resolve_ref(alias)
                for suffix, arm in (("l4", "M2"), ("l5", "M3")):
                    derived = self.snapshots.derive_arm_snapshot(
                        self.p0.snapshot_hash, s30.snapshot_hash, arm
                    )
                    self._write_ref(f"{alias}-{suffix}", derived)

    def run(self) -> dict[str, Any]:
        """Run to terminal completion, or leave a durable fail-closed marker."""

        lock = DurableFileLock(self.root / "protocol.lock")
        with lock:
            rows = self._prepare_run()
            self._restore_refs_from_completions(rows)
            self._run_gate0(rows)
            start = len(rows)
            for job in self.schedule["jobs"][start:]:
                context = self._context(job)
                try:
                    self._verify_runtime_state()
                    snapshot_before = self.snapshots.open(context.snapshot_hash)
                    if job["phase"] == "train":
                        gate0 = self._gate0_status()
                        if gate0 is None or gate0.get("status") != "passed":
                            raise Gate0Error("TRAIN cannot start before Gate 0 passes")
                        assignment = self._assignment(context)
                        self.protected_ledger.assert_training_assignment(assignment)
                        execution = self.training_executor.run(context, assignment)
                        self._validate_train_child(context, assignment, execution)
                        row = self._commit_job(
                            context, execution, assignment=assignment
                        )
                        self._publish_train_ref(context, assignment, execution)
                    else:
                        if job["phase"] in {"dev", "holdout"} and job.get(
                            "writes_store"
                        ):
                            raise ProtocolIdentityError(
                                "evaluation job requested a write"
                            )
                        execution = self.frozen_executor.run(context)
                        row = self._commit_job(context, execution)
                    self.snapshots.open(snapshot_before.snapshot_hash)
                    self._verify_runtime_state()
                    rows.append(row)
                    self._rewrite_normalized(rows)
                except Exception as exc:
                    self._write_failure([str(job["job_id"])], exc)
                    raise
            if len(rows) != 326:
                raise ProtocolIdentityError(
                    f"protocol ended with {len(rows)} normalized rows"
                )
            validate_results_against_schedule(rows, self.schedule)
            self._verify_runtime_state()
            summary = {
                "schema": "pokechamp-agenticsts-protocol-complete-v1",
                "status": "complete",
                "protocol_sha256": self.protocol_hash,
                "normalized_results": str(self.normalized_path.resolve()),
                "normalized_results_sha256": sha256_file(self.normalized_path),
                "completed_jobs": len(rows),
                "live_battles": 326,
                "live_processes": 317,
                "gate0": dict(self._gate0_status() or {}),
                "snapshot_refs": {
                    "P0": self.p0.snapshot_hash,
                    **{
                        f"lineage-{lineage}:S30": self._resolve_ref(
                            f"lineage-{lineage}:S30"
                        ).snapshot_hash
                        for lineage in (1, 2, 3)
                    },
                },
            }
            _write_or_verify_json(self.root / "complete.json", summary)
            return summary

    def render_all_commands(self) -> list[dict[str, Any]]:
        """Render all 317 process commands without making model/live calls."""

        jobs = self.schedule["jobs"]
        records: list[dict[str, Any]] = []
        first = self._context(jobs[0], materialize=False)
        command = list(self.frozen_executor.render(first))
        records.append(
            {
                "job_ids": [jobs[0]["job_id"]],
                "schedule_indices": [0],
                "phase": "reliability",
                "stage": "exp075_n1",
                "snapshot_ref": "P0",
                "snapshot": first.snapshot_hash,
                "command": command,
                "shell_command": shlex.join(command),
            }
        )
        block_contexts = [self._context(job, materialize=False) for job in jobs[1:11]]
        block_command = list(
            self.frozen_executor.render_reliability_block(block_contexts)
        )
        records.append(
            {
                "job_ids": [job["job_id"] for job in jobs[1:11]],
                "schedule_indices": list(range(1, 11)),
                "phase": "reliability",
                "stage": "exp075_n10_continuous",
                "snapshot_ref": "P0",
                "snapshot": block_contexts[0].snapshot_hash,
                "command": block_command,
                "shell_command": shlex.join(block_command),
            }
        )
        for job in jobs[11:]:
            context = self._context(job, materialize=False)
            if job["phase"] == "train":
                assignment = self._assignment(context)
                command = list(self.training_executor.render(context, assignment))
            else:
                command = list(self.frozen_executor.render(context))
            records.append(
                {
                    "job_ids": [job["job_id"]],
                    "schedule_indices": [job["schedule_index"]],
                    "phase": job["phase"],
                    "stage": job["stage"],
                    "arm": job["arm"],
                    "snapshot_ref": self._snapshot_ref_for_job(job),
                    "snapshot": context.snapshot_hash,
                    "experience_index": context.experience_index,
                    "command": command,
                    "shell_command": shlex.join(command),
                }
            )
        if len(records) != 317 or sum(len(row["job_ids"]) for row in records) != 326:
            raise ProtocolIdentityError("dry-run rendering does not cover the schedule")
        return records


__all__ = [
    "AgenticSTSProtocolController",
    "FrozenJobExecutor",
    "Gate0Error",
    "JobContext",
    "JobExecution",
    "JobExecutionError",
    "OrchestratedTrainingExecutor",
    "ProtocolError",
    "ProtocolFrozenArtifacts",
    "ProtocolIdentityError",
    "ProtocolManifests",
    "ProtocolRuntimeConfig",
    "RELIABILITY_BLOCK_ID",
    "SubprocessProtocolExecutor",
    "TrainingJobExecutor",
]
