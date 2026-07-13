#!/usr/bin/env python3
"""Analyze validated fixed-team ``off``/``read_only`` paired replicates.

The EXP-074 runner writes one ``experiment_*.json`` under each condition's
``battle_log`` directory.  This tool refuses to aggregate those files until
the experiment contract is proven:

* one result file per condition and the expected number of battles;
* identical ordered fixed-team pairings and config within each A/B pair;
* identical manifest, runtime commit, and dirty patch across all runs;
* ``damagecalc`` explicitly present in ``meta.argv``;
* read-only memory hash, decision telemetry, fail-open, snapshot, and
  600-token ceiling checks.

After validation it reports per-replicate discordant pairs and exact
two-sided McNemar p-values.  The development-set effect gets a conditional
30-matchup cluster t interval and fixed-seed matchup bootstrap; only three
execution blocks exist, so the report explicitly makes no run/time/model
cluster or global-default-on claim.  EXP-073 is intentionally not mixed into
the fresh EXP-074 result.

Usage::

    uv run python scripts/exp/analyze_paired_replicates.py \
      .temp/experiments/active/EXP-074-memory-ab-replication \
      --expected-commit 4a20cb2 \
      --expected-manifest-hash sha256:564353a6... \
      --expected-memory-hash 92945417... \
      --expected-application-seeds 42 7 99
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import statistics
import sys
from collections import Counter
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Sequence

from scipy.stats import t as student_t

from pokechamp.memory.models import BattleMemorySnapshot, Provenance
from pokechamp.memory.stores import compute_store_hash
from pokechamp.memory.validation import assert_snapshot_no_oracle


ALLOWED_MEMORY_CONFIG_DIFFS = {
    "memory_mode",
    "memory_schema_version",
    "memory_snapshot_hash",
    "memory_store",
}
SECONDARY_METRICS = (
    "turns",
    "in_turn_graph_calls",
    "prompt_tokens",
    "completion_tokens",
    "elapsed_seconds",
    "json_parse_failures",
    "action_fallbacks",
)
EXPECTED_COMMON_CONFIG = {
    "algorithm": "react",
    "backend": "ollama/glm-5.1:cloud",
    "player_name": "pokechamp",
    "opponent_name": "abyssal",
    "opponent_backend": "gemini-2.5-pro",
    "opponent_algorithm": "io",
    "battle_format": "gen9ou",
    "temperature": 0.3,
    "max_tokens": 65536,
    "max_tool_calls": 5,
    "enable_dynamic_flags": False,
    "enable_dynamic_calcs": False,
    "enable_showdown_oracle": True,
    "oracle_backend": "damagecalc",
    "enable_llm_lead_selection": True,
    "critic_backend": "",
    "preview_backend": "",
    "plan_reconcile": True,
    "team_mode": "fixed",
    "llm_call_metric": "in_turn_graph_only_excludes_preview",
}
EXPECTED_SNAPSHOT_FIELDS = {item.name for item in fields(BattleMemorySnapshot)}
EXPECTED_PROVENANCE_FIELDS = {item.name for item in fields(Provenance)}


class AnalysisError(ValueError):
    """The run artifacts do not prove the paired-experiment contract."""


@dataclass(frozen=True)
class RunData:
    """A validated experiment result and its ordered fixed-team outcomes."""

    path: Path
    payload: dict[str, Any]
    mode: str
    pairings: tuple[tuple[int, int], ...]
    outcomes: tuple[int, ...]
    telemetry_max_tokens: int = 0
    telemetry_rows: int = 0
    telemetry_summary: dict[str, Any] = field(default_factory=dict)
    dirty_patch_sha256: str = ""

    @property
    def config(self) -> dict[str, Any]:
        return self.payload["config"]

    @property
    def meta(self) -> dict[str, Any]:
        return self.payload["meta"]

    @property
    def battles(self) -> list[dict[str, Any]]:
        return self.payload["battles"]


@dataclass(frozen=True)
class ReplicateData:
    """One application-seed-stratified off/read-only comparison."""

    label: str
    off: RunData
    read_only: RunData


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AnalysisError(f"cannot read experiment JSON {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise AnalysisError(f"experiment JSON root must be an object: {path}")
    return value


def _single_result(log_dir: Path) -> Path:
    paths = sorted(log_dir.glob("experiment_*.json"))
    if len(paths) != 1:
        raise AnalysisError(
            f"expected exactly one experiment_*.json in {log_dir}, found {len(paths)}"
        )
    return paths[0]


def discover_result_pairs(root: Path) -> list[tuple[str, Path, Path]]:
    """Discover complete ``rep-NN-off/read-only`` result pairs."""
    labels: set[str] = set()
    for directory in root.glob("rep-*-off"):
        labels.add(directory.name.removesuffix("-off"))
    for directory in root.glob("rep-*-read-only"):
        labels.add(directory.name.removesuffix("-read-only"))
    if not labels:
        raise AnalysisError(f"no rep-*-off/read-only directories under {root}")

    result: list[tuple[str, Path, Path]] = []
    for label in sorted(labels):
        off_log = root / f"{label}-off" / "battle_log"
        ro_log = root / f"{label}-read-only" / "battle_log"
        if not off_log.is_dir() or not ro_log.is_dir():
            raise AnalysisError(f"incomplete condition directories for {label}")
        result.append((label, _single_result(off_log), _single_result(ro_log)))
    return result


def _argv_value(meta: dict[str, Any], option: str) -> str | None:
    argv = meta.get("argv") or []
    if not isinstance(argv, list):
        return None
    for index, value in enumerate(argv[:-1]):
        if value == option:
            return str(argv[index + 1])
    return None


def _normalize_hash(value: Any) -> str:
    text = str(value or "")
    return text.removeprefix("sha256:")


def _patch_hash(path: Path, meta: dict[str, Any]) -> str:
    if not meta.get("git_dirty"):
        return ""
    name = str(meta.get("dirty_patch_file") or "")
    if not name:
        raise AnalysisError(f"dirty run has no dirty_patch_file: {path}")
    patch = path.parent / name
    if not patch.is_file():
        raise AnalysisError(f"dirty patch is missing: {patch}")
    return hashlib.sha256(patch.read_bytes()).hexdigest()


def _read_telemetry(
    path: Path, expected_decisions_by_battle: dict[str, int]
) -> tuple[int, int, dict[str, Any]]:
    telemetry = path.parent / "memory" / "decisions.jsonl"
    if not telemetry.is_file():
        raise AnalysisError(f"read_only telemetry is missing: {telemetry}")
    rows = 0
    max_tokens = 0
    decisions_by_battle: Counter[str] = Counter()
    token_values: list[float] = []
    latency_values: list[float] = []
    skill_ids: Counter[str] = Counter()
    episode_ids: Counter[str] = Counter()
    guide_ids: Counter[str] = Counter()
    l4_hits = 0
    l5_hits = 0
    decision_identities: set[tuple[str, int, int]] = set()
    snapshot_ids: set[str] = set()
    required_fields = {
        "timestamp",
        "battle_tag",
        "battle_format",
        "turn",
        "decision_index",
        "decision_type",
        "snapshot_id",
        "snapshot_fingerprint",
        "retrieved_skill_ids",
        "retrieved_episode_ids",
        "guide_id",
        "estimated_tokens",
        "retrieval_latency_ms",
        "failopen",
        "action_chosen",
        "legal_action_count",
        "snapshot",
    }
    for line_no, raw in enumerate(
        telemetry.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not raw.strip():
            continue
        try:
            record = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AnalysisError(
                f"invalid telemetry JSON at {telemetry}:{line_no}: {exc}"
            ) from exc
        if not isinstance(record, dict):
            raise AnalysisError(
                f"telemetry row must be an object at {telemetry}:{line_no}"
            )
        missing_fields = required_fields - set(record)
        if missing_fields:
            raise AnalysisError(
                f"missing telemetry fields {sorted(missing_fields)} at "
                f"{telemetry}:{line_no}"
            )
        rows += 1
        if not isinstance(record["failopen"], bool):
            raise AnalysisError(f"invalid failopen type at {telemetry}:{line_no}")
        if record["failopen"]:
            raise AnalysisError(f"memory fail-open at {telemetry}:{line_no}")
        snapshot = record.get("snapshot")
        if not isinstance(snapshot, dict):
            raise AnalysisError(f"missing decision snapshot at {telemetry}:{line_no}")
        try:
            assert_snapshot_no_oracle(snapshot)
        except Exception as exc:
            raise AnalysisError(
                f"oracle/hidden field in snapshot at {telemetry}:{line_no}: {exc}"
            ) from exc
        provenance = snapshot.get("provenance")
        if (
            set(snapshot) != EXPECTED_SNAPSHOT_FIELDS
            or not isinstance(provenance, dict)
            or set(provenance) != EXPECTED_PROVENANCE_FIELDS
        ):
            raise AnalysisError(
                f"unknown/missing snapshot fields at {telemetry}:{line_no}"
            )
        try:
            parsed_snapshot = BattleMemorySnapshot.from_dict(snapshot)
        except Exception as exc:
            raise AnalysisError(
                f"invalid typed snapshot at {telemetry}:{line_no}: {exc}"
            ) from exc
        battle_tag = record["battle_tag"]
        if not isinstance(battle_tag, str) or not battle_tag:
            raise AnalysisError(f"missing battle_tag at {telemetry}:{line_no}")
        snapshot_id = record["snapshot_id"]
        snapshot_fingerprint = record["snapshot_fingerprint"]
        if (
            not isinstance(snapshot_id, str)
            or not snapshot_id
            or not isinstance(snapshot_fingerprint, str)
            or len(snapshot_fingerprint) != 64
            or any(char not in "0123456789abcdef" for char in snapshot_fingerprint)
            or parsed_snapshot.battle_tag != battle_tag
            or parsed_snapshot.snapshot_id != snapshot_id
            or parsed_snapshot.fingerprint() != snapshot_fingerprint
        ):
            raise AnalysisError(
                f"telemetry snapshot identity mismatch at {telemetry}:{line_no}"
            )
        for field_name in ("battle_format", "decision_type"):
            value = record[field_name]
            if (
                not isinstance(value, str)
                or not value
                or getattr(parsed_snapshot, field_name) != value
            ):
                raise AnalysisError(
                    f"telemetry/snapshot {field_name} mismatch at "
                    f"{telemetry}:{line_no}"
                )
        for field_name in ("turn", "decision_index"):
            value = record[field_name]
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or value < 0
                or getattr(parsed_snapshot, field_name) != value
            ):
                raise AnalysisError(
                    f"telemetry/snapshot {field_name} mismatch at "
                    f"{telemetry}:{line_no}"
                )
        decision_identity = (
            battle_tag,
            int(record["turn"]),
            int(record["decision_index"]),
        )
        if decision_identity in decision_identities or snapshot_id in snapshot_ids:
            raise AnalysisError(
                f"duplicate telemetry decision identity at {telemetry}:{line_no}"
            )
        decision_identities.add(decision_identity)
        snapshot_ids.add(snapshot_id)
        timestamp = record["timestamp"]
        legal_action_count = record["legal_action_count"]
        if (
            not isinstance(timestamp, (int, float))
            or isinstance(timestamp, bool)
            or not math.isfinite(float(timestamp))
            or float(timestamp) != parsed_snapshot.timestamp
            or not isinstance(legal_action_count, int)
            or isinstance(legal_action_count, bool)
            or legal_action_count < 0
            or legal_action_count != len(parsed_snapshot.available_actions)
        ):
            raise AnalysisError(
                f"invalid telemetry numeric fields at {telemetry}:{line_no}"
            )
        decisions_by_battle[battle_tag] += 1
        tokens = record["estimated_tokens"]
        if not isinstance(tokens, int) or isinstance(tokens, bool):
            raise AnalysisError(f"invalid estimated_tokens at {telemetry}:{line_no}")
        if tokens < 0 or tokens > 600:
            raise AnalysisError(
                f"memory token ceiling violation ({tokens}) at {telemetry}:{line_no}"
            )
        max_tokens = max(max_tokens, tokens)
        latency = record.get("retrieval_latency_ms")
        if (
            not isinstance(latency, (int, float))
            or isinstance(latency, bool)
            or not math.isfinite(float(latency))
        ):
            raise AnalysisError(
                f"missing/non-finite retrieval latency at {telemetry}:{line_no}"
            )
        if float(latency) < 0:
            raise AnalysisError(f"negative retrieval latency at {telemetry}:{line_no}")
        token_values.append(float(tokens))
        latency_values.append(float(latency))
        raw_skills = record["retrieved_skill_ids"]
        raw_episodes = record["retrieved_episode_ids"]
        raw_guide = record["guide_id"]
        if (
            not isinstance(raw_skills, list)
            or not all(isinstance(value, str) for value in raw_skills)
            or not isinstance(raw_episodes, list)
            or not all(isinstance(value, str) for value in raw_episodes)
            or raw_guide is not None
            and not isinstance(raw_guide, str)
        ):
            raise AnalysisError(
                f"invalid retrieved memory IDs at {telemetry}:{line_no}"
            )
        skills = raw_skills
        episodes = raw_episodes
        guide = raw_guide or ""
        skill_ids.update(skills)
        episode_ids.update(episodes)
        if guide:
            guide_ids.update([guide])
        l5_hits += bool(skills)
        l4_hits += bool(episodes or guide)
    if rows == 0:
        raise AnalysisError(f"read_only telemetry has no rows: {telemetry}")
    if dict(decisions_by_battle) != expected_decisions_by_battle:
        raise AnalysisError(
            "telemetry battle tags/decision counts do not match result JSON: "
            f"expected {expected_decisions_by_battle}, "
            f"found {dict(decisions_by_battle)}: {telemetry}"
        )

    def _p95(values: list[float]) -> float:
        ordered = sorted(values)
        return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]

    return (
        rows,
        max_tokens,
        {
            "tokens_mean": statistics.fmean(token_values),
            "tokens_p95": _p95(token_values),
            "tokens_max": max(token_values),
            "retrieval_latency_ms_mean": statistics.fmean(latency_values),
            "retrieval_latency_ms_p95": _p95(latency_values),
            "retrieval_latency_ms_max": max(latency_values),
            "l4_hit_rate": l4_hits / rows,
            "l5_hit_rate": l5_hits / rows,
            "retrieved_skill_id_counts": dict(sorted(skill_ids.items())),
            "retrieved_episode_id_counts": dict(sorted(episode_ids.items())),
            "guide_id_counts": dict(sorted(guide_ids.items())),
        },
    )


def load_run(
    path: Path,
    mode: str,
    *,
    expected_battles: int,
    expected_manifest_hash: str = "",
    expected_memory_hash: str = "",
    expected_commit: str = "",
) -> RunData:
    """Load and validate one run independently of its paired condition."""
    payload = _load_json(path)
    for key in ("config", "meta", "summary", "battles"):
        if key not in payload:
            raise AnalysisError(f"missing {key!r} in {path}")
    config = payload["config"]
    meta = payload["meta"]
    summary = payload["summary"]
    battles = payload["battles"]
    if not all(
        isinstance(value, dict) for value in (config, meta, summary)
    ) or not isinstance(battles, list):
        raise AnalysisError(f"invalid top-level result schema: {path}")

    if int(payload.get("result_schema_version", 0)) < 2:
        raise AnalysisError(f"result schema lacks EXP-074 observability fields: {path}")
    wrong_common = {
        key: (expected, config.get(key))
        for key, expected in EXPECTED_COMMON_CONFIG.items()
        if config.get(key) != expected
    }
    if wrong_common:
        raise AnalysisError(f"unexpected common config values {wrong_common}: {path}")

    if config.get("memory_mode") != mode:
        raise AnalysisError(
            f"expected memory_mode={mode!r}, got {config.get('memory_mode')!r}: {path}"
        )
    if config.get("team_mode") != "fixed":
        raise AnalysisError(f"run is not fixed-team: {path}")
    if len(battles) != expected_battles:
        raise AnalysisError(
            f"expected {expected_battles} battles, got {len(battles)}: {path}"
        )
    if int(config.get("n_battles", -1)) != expected_battles:
        raise AnalysisError(f"config.n_battles mismatch: {path}")
    if int(summary.get("n_battles", -1)) != expected_battles:
        raise AnalysisError(f"summary.n_battles mismatch: {path}")

    manifest_hash = _normalize_hash(config.get("team_manifest_hash"))
    if expected_manifest_hash and manifest_hash != _normalize_hash(
        expected_manifest_hash
    ):
        raise AnalysisError(f"unexpected manifest hash {manifest_hash}: {path}")
    commit = str(meta.get("git_commit") or "")
    if expected_commit and not commit.startswith(expected_commit):
        raise AnalysisError(f"unexpected git commit {commit}: {path}")
    if not isinstance(meta.get("git_dirty_files"), list) or not isinstance(
        meta.get("git_dirty_file_hashes"), dict
    ):
        raise AnalysisError(f"dirty-file content provenance is missing: {path}")
    dirty_files = meta["git_dirty_files"]
    dirty_hashes = meta["git_dirty_file_hashes"]
    if (
        any(not isinstance(value, str) or not value for value in dirty_files)
        or len(set(dirty_files)) != len(dirty_files)
        or set(dirty_hashes) != set(dirty_files)
        or bool(meta.get("git_dirty")) != bool(dirty_files)
    ):
        raise AnalysisError(f"dirty-file provenance is internally inconsistent: {path}")
    for filename, digest in dirty_hashes.items():
        if digest is not None and (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
        ):
            raise AnalysisError(f"invalid dirty-file SHA-256 for {filename!r}: {path}")
    oracle_backend = _argv_value(meta, "--oracle_backend")
    if oracle_backend != "damagecalc":
        raise AnalysisError(
            f"--oracle_backend damagecalc was not explicit in meta.argv: {path}"
        )

    teams = config.get("teams") or {}
    player_indices = ((teams.get("player") or {}).get("indices")) or []
    opponent_indices = ((teams.get("opponent") or {}).get("indices")) or []
    if (
        len(player_indices) != expected_battles
        or len(opponent_indices) != expected_battles
    ):
        raise AnalysisError(f"config team-index arrays have wrong length: {path}")
    expected_pairings = tuple(
        (int(player_idx), int(opponent_idx))
        for player_idx, opponent_idx in zip(player_indices, opponent_indices)
    )
    if len(expected_pairings) != expected_battles:
        raise AnalysisError(f"config team-index sequence is incomplete: {path}")

    pairings: list[tuple[int, int]] = []
    outcomes: list[int] = []
    battle_tags: set[str] = set()
    for index, battle in enumerate(battles):
        if battle.get("battle_index") != index:
            raise AnalysisError(f"battle_index mismatch at battle {index}: {path}")
        battle_tag = str(battle.get("battle_tag") or "")
        if not battle_tag or battle_tag in battle_tags:
            raise AnalysisError(
                f"missing/duplicate battle_tag at battle {index}: {path}"
            )
        battle_tags.add(battle_tag)
        if battle.get("outcome") not in ("win", "loss"):
            raise AnalysisError(f"tie/unresolved outcome at battle {index}: {path}")
        if battle.get("tied") is not False or battle.get("finished") is not True:
            raise AnalysisError(f"invalid terminal flags at battle {index}: {path}")
        if battle.get("initiator") not in ("player", "opponent"):
            raise AnalysisError(f"missing initiator at battle {index}: {path}")
        if battle.get("team_integrity_verified") is not True:
            raise AnalysisError(
                f"actual team fingerprint mismatch at battle {index}: {path}"
            )
        for side in ("player", "opponent"):
            expected_fingerprint = battle.get(f"expected_{side}_team_fingerprint")
            actual_fingerprint = battle.get(f"actual_{side}_team_fingerprint")
            if (
                not isinstance(expected_fingerprint, str)
                or len(expected_fingerprint) != 71
                or not expected_fingerprint.startswith("sha256:")
                or any(
                    char not in "0123456789abcdef"
                    for char in expected_fingerprint.removeprefix("sha256:")
                )
                or actual_fingerprint != expected_fingerprint
            ):
                raise AnalysisError(
                    f"{side} team fingerprint fields disagree at battle "
                    f"{index}: {path}"
                )
        if (
            int(battle.get("player_team_rejections", -1)) != 0
            or int(battle.get("opponent_team_rejections", -1)) != 0
        ):
            raise AnalysisError(f"team rejection/fallback at battle {index}: {path}")
        if battle.get("preview_status") != "llm_ok":
            raise AnalysisError(f"preview fallback at battle {index}: {path}")
        if int(battle.get("graph_invocation_errors", -1)) != 0:
            raise AnalysisError(f"LangGraph invocation error at battle {index}: {path}")
        if int(battle.get("memory_retrieval_errors", -1)) != 0:
            raise AnalysisError(f"memory retrieval error at battle {index}: {path}")
        if int(battle.get("memory_telemetry_errors", -1)) != 0:
            raise AnalysisError(f"memory telemetry error at battle {index}: {path}")
        try:
            pairing = (
                int(battle["player_team_idx"]),
                int(battle["opponent_team_idx"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise AnalysisError(
                f"invalid fixed pairing at battle {index}: {path}"
            ) from exc
        won = battle.get("won")
        if won not in (0, 1, False, True):
            raise AnalysisError(f"invalid win outcome at battle {index}: {path}")
        pairings.append(pairing)
        outcomes.append(int(bool(won)))
        expected_won = 1 if battle["outcome"] == "win" else 0
        if int(bool(won)) != expected_won:
            raise AnalysisError(f"won/outcome mismatch at battle {index}: {path}")
        for metric in SECONDARY_METRICS:
            value = battle.get(metric)
            if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise AnalysisError(
                    f"missing/non-finite metric {metric!r} at battle {index}: {path}"
                )
            if float(value) < 0:
                raise AnalysisError(
                    f"negative metric {metric!r} at battle {index}: {path}"
                )
    if len(set(pairings)) != len(pairings):
        raise AnalysisError(f"duplicate fixed-team pairing in {path}")
    if tuple(pairings) != expected_pairings:
        raise AnalysisError(f"battle pairings differ from config team indices: {path}")
    wins = sum(outcomes)
    if int(summary.get("wins", -1)) != wins:
        raise AnalysisError(f"summary.wins does not match battles: {path}")
    if int(summary.get("ties", -1)) != 0 or int(summary.get("unresolved", -1)) != 0:
        raise AnalysisError(f"summary reports tie/unresolved battle: {path}")
    if int(summary.get("memory_retrieval_errors", -1)) != 0:
        raise AnalysisError(f"summary reports memory retrieval errors: {path}")
    if int(summary.get("memory_telemetry_errors", -1)) != 0:
        raise AnalysisError(f"summary reports memory telemetry errors: {path}")
    if int(summary.get("graph_invocation_errors", -1)) != 0:
        raise AnalysisError(f"summary reports LangGraph invocation errors: {path}")
    if int(summary.get("memory_failopen_count", -1)) != 0:
        raise AnalysisError(f"summary reports memory fail-open: {path}")
    if (
        int(summary.get("team_integrity_failures", -1)) != 0
        or int(summary.get("team_rejections", -1)) != 0
    ):
        raise AnalysisError(f"summary reports team integrity failure: {path}")
    expected_parse_failures = sum(
        int(battle["json_parse_failures"]) for battle in battles
    )
    if int(summary.get("json_parse_failures", -1)) != expected_parse_failures:
        raise AnalysisError(f"summary parse-failure count mismatch: {path}")
    elapsed_total = sum(float(battle["elapsed_seconds"]) for battle in battles)
    try:
        summary_elapsed = float(summary["total_time_seconds"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AnalysisError(f"invalid summary total time: {path}") from exc
    if (
        not math.isfinite(summary_elapsed)
        or abs(summary_elapsed - elapsed_total) > 0.11
    ):
        raise AnalysisError(f"summary total time does not match battles: {path}")

    telemetry_rows = 0
    telemetry_max = 0
    telemetry_summary: dict[str, Any] = {}
    memory_hash = _normalize_hash(config.get("memory_snapshot_hash"))
    if mode == "read_only":
        if not config.get("memory_store"):
            raise AnalysisError(f"read_only run has no memory_store: {path}")
        if expected_memory_hash and memory_hash != _normalize_hash(
            expected_memory_hash
        ):
            raise AnalysisError(
                f"unexpected memory snapshot hash {memory_hash}: {path}"
            )
        if int(config.get("memory_schema_version", -1)) != 1:
            raise AnalysisError(f"unexpected memory schema version: {path}")
        store_path = Path(str(config["memory_store"]))
        if not store_path.is_absolute():
            store_path = Path(str(meta.get("repo_root") or ".")) / store_path
        current_store_hash = compute_store_hash(str(store_path))
        if _normalize_hash(current_store_hash) != memory_hash:
            raise AnalysisError(
                f"memory store mutated or unavailable: expected {memory_hash}, "
                f"current {_normalize_hash(current_store_hash)}"
            )
        expected_decisions_by_battle: dict[str, int] = {}
        for battle in battles:
            battle_tag = str(battle["battle_tag"])
            try:
                decision_count = int(
                    (battle.get("memory") or {})["memory_decisions_total"]
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise AnalysisError(
                    f"invalid per-battle memory decision count: {path}"
                ) from exc
            if decision_count < 0:
                raise AnalysisError(f"negative memory decision count: {path}")
            if int(battle.get("memory_retrieval_attempts", -1)) != decision_count:
                raise AnalysisError(
                    f"memory retrieval attempts do not match decisions: {path}"
                )
            expected_decisions_by_battle[battle_tag] = decision_count
        telemetry_rows, telemetry_max, telemetry_summary = _read_telemetry(
            path, expected_decisions_by_battle
        )
        if int(summary.get("memory_decisions_total", -1)) != telemetry_rows:
            raise AnalysisError(f"memory decision count mismatch: {path}")
        if int(summary.get("memory_retrieval_attempts", -1)) != telemetry_rows:
            raise AnalysisError(f"memory retrieval-attempt count mismatch: {path}")
        per_battle_decisions = sum(
            int((battle.get("memory") or {}).get("memory_decisions_total", 0))
            for battle in battles
        )
        if per_battle_decisions != telemetry_rows:
            raise AnalysisError(f"per-battle memory decision count mismatch: {path}")
    else:
        if (
            config.get("memory_store") not in (None, "")
            or memory_hash
            or config.get("memory_schema_version") is not None
        ):
            raise AnalysisError(
                f"off run unexpectedly references a memory store: {path}"
            )
        telemetry = path.parent / "memory" / "decisions.jsonl"
        if telemetry.exists() and telemetry.stat().st_size:
            raise AnalysisError(
                f"off run contains non-empty memory telemetry: {telemetry}"
            )
        if int(summary.get("memory_decisions_total", -1)) != 0 or any(
            battle.get("memory") for battle in battles
        ):
            raise AnalysisError(f"off run contains memory decision state: {path}")
        if int(summary.get("memory_retrieval_attempts", -1)) != 0 or any(
            int(battle.get("memory_retrieval_attempts", -1)) != 0 for battle in battles
        ):
            raise AnalysisError(f"off run contains memory retrieval attempts: {path}")

    return RunData(
        path=path,
        payload=payload,
        mode=mode,
        pairings=tuple(pairings),
        outcomes=tuple(outcomes),
        telemetry_max_tokens=telemetry_max,
        telemetry_rows=telemetry_rows,
        telemetry_summary=telemetry_summary,
        dirty_patch_sha256=_patch_hash(path, meta),
    )


def _config_differences(left: dict[str, Any], right: dict[str, Any]) -> set[str]:
    return {key for key in set(left) | set(right) if left.get(key) != right.get(key)}


def validate_replicate(label: str, off: RunData, read_only: RunData) -> None:
    """Prove that memory is the only intended difference in one pair."""
    if off.pairings != read_only.pairings:
        raise AnalysisError(f"ordered team pairings differ within {label}")
    off_initiators = tuple(battle["initiator"] for battle in off.battles)
    read_only_initiators = tuple(battle["initiator"] for battle in read_only.battles)
    if off_initiators != read_only_initiators:
        raise AnalysisError(f"initiator sequence differs within {label}")
    config_diff = _config_differences(off.config, read_only.config)
    unexpected = config_diff - ALLOWED_MEMORY_CONFIG_DIFFS
    if unexpected:
        raise AnalysisError(
            f"non-memory config differences within {label}: {sorted(unexpected)}"
        )
    if not config_diff or "memory_mode" not in config_diff:
        raise AnalysisError(
            f"memory mode is not an actual config difference in {label}"
        )
    if off.meta.get("git_commit") != read_only.meta.get("git_commit"):
        raise AnalysisError(f"git commit differs within {label}")
    if off.meta.get("git_dirty_files") != read_only.meta.get("git_dirty_files"):
        raise AnalysisError(f"dirty file set differs within {label}")
    if off.meta.get("git_dirty_file_hashes") != read_only.meta.get(
        "git_dirty_file_hashes"
    ):
        raise AnalysisError(f"dirty file content hashes differ within {label}")
    if off.dirty_patch_sha256 != read_only.dirty_patch_sha256:
        raise AnalysisError(f"dirty patch content differs within {label}")


def _cross_replicate_config(config: dict[str, Any]) -> dict[str, Any]:
    ignored = ALLOWED_MEMORY_CONFIG_DIFFS | {"seed"}
    return {key: value for key, value in config.items() if key not in ignored}


def validate_replicates(
    replicates: Sequence[ReplicateData],
    *,
    expected_replicates: int,
    expected_application_seeds: Sequence[int] = (),
) -> None:
    if len(replicates) != expected_replicates:
        raise AnalysisError(
            f"expected {expected_replicates} replicates, found {len(replicates)}"
        )
    expected_labels = [
        f"rep-{index:02d}" for index in range(1, expected_replicates + 1)
    ]
    labels = [replicate.label for replicate in replicates]
    if labels != expected_labels:
        raise AnalysisError(f"replicate labels/order mismatch: {labels}")
    first = replicates[0]
    reference_config = _cross_replicate_config(first.off.config)
    reference_pairings = first.off.pairings
    reference_commit = first.off.meta.get("git_commit")
    reference_dirty = first.off.dirty_patch_sha256
    reference_dirty_hashes = first.off.meta.get("git_dirty_file_hashes")
    seeds: list[int] = []
    for replicate in replicates:
        validate_replicate(replicate.label, replicate.off, replicate.read_only)
        if _cross_replicate_config(replicate.off.config) != reference_config:
            raise AnalysisError(
                f"non-seed config differs across replicates: {replicate.label}"
            )
        if replicate.off.pairings != reference_pairings:
            raise AnalysisError(
                f"ordered manifest pairings differ across replicates: {replicate.label}"
            )
        if replicate.off.meta.get("git_commit") != reference_commit:
            raise AnalysisError(
                f"git commit differs across replicates: {replicate.label}"
            )
        if replicate.off.dirty_patch_sha256 != reference_dirty:
            raise AnalysisError(
                f"dirty patch differs across replicates: {replicate.label}"
            )
        if replicate.off.meta.get("git_dirty_file_hashes") != reference_dirty_hashes:
            raise AnalysisError(
                f"dirty file content differs across replicates: {replicate.label}"
            )
        seeds.append(int(replicate.off.config.get("seed")))
    if expected_application_seeds and seeds != list(expected_application_seeds):
        raise AnalysisError(
            "application seed sequence mismatch: "
            f"expected {list(expected_application_seeds)}, got {seeds}"
        )

    planned_order = [
        (
            (replicate.off, replicate.read_only)
            if index % 2 == 0
            else (replicate.read_only, replicate.off)
        )
        for index, replicate in enumerate(replicates)
    ]
    previous_end: datetime | None = None
    for first_run, second_run in planned_order:
        first_end = datetime.fromisoformat(str(first_run.payload["timestamp"]))
        second_end = datetime.fromisoformat(str(second_run.payload["timestamp"]))
        first_start = first_end - timedelta(
            seconds=float(first_run.payload["summary"]["total_time_seconds"])
        )
        second_start = second_end - timedelta(
            seconds=float(second_run.payload["summary"]["total_time_seconds"])
        )
        if first_end > second_start:
            raise AnalysisError(
                "planned sequential condition order/interval overlaps: "
                f"{first_run.path}"
            )
        if previous_end is not None and previous_end > first_start:
            raise AnalysisError(
                f"execution blocks overlap or ran out of order: {first_run.path}"
            )
        previous_end = second_end


def exact_mcnemar_p(b: int, c: int) -> float:
    """Two-sided exact binomial McNemar p-value for discordant counts."""
    if b < 0 or c < 0:
        raise ValueError("discordant counts must be non-negative")
    n = b + c
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, k) for k in range(min(b, c) + 1)) / (2**n)
    return min(1.0, 2.0 * tail)


def _percentile(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        raise ValueError("cannot take percentile of an empty sample")
    position = (len(ordered) - 1) * q
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def conditional_matchup_inference(
    effect_matrix: Sequence[Sequence[float]],
    *,
    samples: int = 100_000,
    seed: int = 740_074,
    scale: float = 100.0,
) -> dict[str, Any]:
    """Conditional inference across the 30 matchup clusters.

    Each matchup's effect is first averaged over the fixed execution blocks.
    The t interval and percentile bootstrap then resample matchup IDs only,
    retaining all blocks.  This does *not* generalize over run/time/model
    clusters; with only three blocks that dimension cannot be estimated.
    """
    if samples <= 0:
        raise ValueError("bootstrap samples must be positive")
    rows = len(effect_matrix)
    columns = len(effect_matrix[0]) if rows else 0
    if rows < 2 or columns < 2:
        raise ValueError("conditional inference needs at least 2 blocks and 2 pairs")
    if any(len(row) != columns for row in effect_matrix):
        raise ValueError("effect matrix must be rectangular")
    matchup_effects = [
        statistics.fmean(effect_matrix[row][column] for row in range(rows))
        for column in range(columns)
    ]
    mean = statistics.fmean(matchup_effects)
    standard_error = statistics.stdev(matchup_effects) / math.sqrt(columns)
    critical = float(student_t.ppf(0.975, df=columns - 1))
    t_low = scale * (mean - critical * standard_error)
    t_high = scale * (mean + critical * standard_error)
    rng = random.Random(seed)
    estimates: list[float] = []
    for _ in range(samples):
        column_sample = [rng.randrange(columns) for _ in range(columns)]
        estimates.append(
            scale
            * statistics.fmean(matchup_effects[column] for column in column_sample)
        )
    return {
        "effect": scale * mean,
        "cluster_t_ci95_pp": [t_low, t_high],
        "matchup_bootstrap_ci95_pp": [
            _percentile(estimates, 0.025),
            _percentile(estimates, 0.975),
        ],
        "matchup_effects": matchup_effects,
        "samples": samples,
        "seed": seed,
        "conditioning": (
            "conditional on the observed execution blocks; matchup IDs are clusters"
        ),
    }


def _replicate_summary(replicate: ReplicateData) -> dict[str, Any]:
    off_wins = sum(replicate.off.outcomes)
    ro_wins = sum(replicate.read_only.outcomes)
    b = sum(
        ro == 1 and off == 0
        for off, ro in zip(replicate.off.outcomes, replicate.read_only.outcomes)
    )
    c = sum(
        ro == 0 and off == 1
        for off, ro in zip(replicate.off.outcomes, replicate.read_only.outcomes)
    )
    concordant_win = sum(
        ro == 1 and off == 1
        for off, ro in zip(replicate.off.outcomes, replicate.read_only.outcomes)
    )
    concordant_loss = sum(
        ro == 0 and off == 0
        for off, ro in zip(replicate.off.outcomes, replicate.read_only.outcomes)
    )
    count = len(replicate.off.outcomes)
    return {
        "label": replicate.label,
        "application_seed": int(replicate.off.config["seed"]),
        "n_pairs": count,
        "off_wins": off_wins,
        "read_only_wins": ro_wins,
        "read_only_win_off_loss": b,
        "read_only_loss_off_win": c,
        "concordant_both_win": concordant_win,
        "concordant_both_loss": concordant_loss,
        "paired_net_wins": b - c,
        "paired_delta_pp": round(100.0 * (b - c) / count, 4),
        "mcnemar_exact_p": round(exact_mcnemar_p(b, c), 8),
        "telemetry_rows": replicate.read_only.telemetry_rows,
        "telemetry_max_tokens": replicate.read_only.telemetry_max_tokens,
        "memory_mechanism": replicate.read_only.telemetry_summary,
        "off_source": str(replicate.off.path),
        "read_only_source": str(replicate.read_only.path),
    }


def _mean_metric(runs: Iterable[RunData], metric: str) -> float:
    values = [float(battle[metric]) for run in runs for battle in run.battles]
    return statistics.fmean(values)


def _secondary_summary(
    replicates: Sequence[ReplicateData],
    *,
    bootstrap_samples: int,
    bootstrap_seed: int,
) -> dict[str, Any]:
    off_runs = [rep.off for rep in replicates]
    ro_runs = [rep.read_only for rep in replicates]
    result: dict[str, Any] = {}
    for metric in SECONDARY_METRICS:
        off_mean = _mean_metric(off_runs, metric)
        ro_mean = _mean_metric(ro_runs, metric)
        relative = 0.0 if off_mean == 0 else 100.0 * (ro_mean - off_mean) / off_mean
        matrix = [
            [
                float(ro_battle[metric]) - float(off_battle[metric])
                for off_battle, ro_battle in zip(rep.off.battles, rep.read_only.battles)
            ]
            for rep in replicates
        ]
        inference = conditional_matchup_inference(
            matrix, samples=bootstrap_samples, seed=bootstrap_seed, scale=1.0
        )
        result[metric] = {
            "off_mean": round(off_mean, 4),
            "read_only_mean": round(ro_mean, 4),
            "paired_mean_delta": round(ro_mean - off_mean, 4),
            "relative_delta_pct": round(relative, 4),
            "paired_cluster_t_ci95": [
                round(value, 4) for value in inference["cluster_t_ci95_pp"]
            ],
            "paired_matchup_bootstrap_ci95": [
                round(value, 4) for value in inference["matchup_bootstrap_ci95_pp"]
            ],
        }
    off_total_tokens = _mean_metric(off_runs, "prompt_tokens") + _mean_metric(
        off_runs, "completion_tokens"
    )
    ro_total_tokens = _mean_metric(ro_runs, "prompt_tokens") + _mean_metric(
        ro_runs, "completion_tokens"
    )
    total_token_matrix = [
        [
            float(ro_battle["prompt_tokens"])
            + float(ro_battle["completion_tokens"])
            - float(off_battle["prompt_tokens"])
            - float(off_battle["completion_tokens"])
            for off_battle, ro_battle in zip(rep.off.battles, rep.read_only.battles)
        ]
        for rep in replicates
    ]
    token_inference = conditional_matchup_inference(
        total_token_matrix,
        samples=bootstrap_samples,
        seed=bootstrap_seed,
        scale=1.0,
    )
    result["total_tokens"] = {
        "off_mean": round(off_total_tokens, 4),
        "read_only_mean": round(ro_total_tokens, 4),
        "paired_mean_delta": round(ro_total_tokens - off_total_tokens, 4),
        "relative_delta_pct": round(
            100.0 * (ro_total_tokens - off_total_tokens) / off_total_tokens, 4
        ),
        "paired_cluster_t_ci95": [
            round(value, 4) for value in token_inference["cluster_t_ci95_pp"]
        ],
        "paired_matchup_bootstrap_ci95": [
            round(value, 4) for value in token_inference["matchup_bootstrap_ci95_pp"]
        ],
    }
    return result


def analyze_replicates(
    replicates: Sequence[ReplicateData],
    *,
    bootstrap_samples: int = 100_000,
    bootstrap_seed: int = 740_074,
    max_token_regression_pct: float = 5.0,
    max_call_regression_pct: float = 5.0,
    max_time_regression_pct: float = 10.0,
) -> dict[str, Any]:
    per_replicate = [_replicate_summary(rep) for rep in replicates]
    b = sum(row["read_only_win_off_loss"] for row in per_replicate)
    c = sum(row["read_only_loss_off_win"] for row in per_replicate)
    n_pairs = sum(row["n_pairs"] for row in per_replicate)
    effect_matrix = [
        [ro - off for off, ro in zip(rep.off.outcomes, rep.read_only.outcomes)]
        for rep in replicates
    ]
    inference = conditional_matchup_inference(
        effect_matrix, samples=bootstrap_samples, seed=bootstrap_seed
    )
    t_low, t_high = inference["cluster_t_ci95_pp"]
    boot_low, boot_high = inference["matchup_bootstrap_ci95_pp"]
    secondary = _secondary_summary(
        replicates,
        bootstrap_samples=bootstrap_samples,
        bootstrap_seed=bootstrap_seed,
    )
    delta_pp = 100.0 * (b - c) / n_pairs
    conditional_superiority = delta_pp > 0.0 and t_low > 0.0 and boot_low > 0.0
    parse_gate = secondary["json_parse_failures"]["paired_mean_delta"] <= 0.0
    fallback_gate = secondary["action_fallbacks"]["paired_mean_delta"] <= 0.0
    token_gate = (
        secondary["total_tokens"]["relative_delta_pct"] <= max_token_regression_pct
    )
    call_gate = (
        secondary["in_turn_graph_calls"]["relative_delta_pct"]
        <= max_call_regression_pct
    )
    time_gate = (
        secondary["elapsed_seconds"]["relative_delta_pct"] <= max_time_regression_pct
    )
    engineering = (
        parse_gate and fallback_gate and token_gate and call_gate and time_gate
    )
    progress_to_holdout = conditional_superiority and engineering
    if progress_to_holdout:
        decision = "proceed_to_fresh_holdout_default_off"
    elif delta_pp < 0 or sum(row["paired_delta_pp"] < 0 for row in per_replicate) >= 2:
        decision = "reject_current_seed_store_and_design_shadow_l4"
    else:
        decision = "keep_experimental_default_off"

    leave_one_out = []
    for omitted in range(len(replicates)):
        kept = [
            effect
            for index, row in enumerate(effect_matrix)
            if index != omitted
            for effect in row
        ]
        leave_one_out.append(
            {
                "omitted": replicates[omitted].label,
                "paired_delta_pp": round(100.0 * statistics.fmean(kept), 4),
            }
        )
    pair_table = []
    for matchup_index, pairing in enumerate(replicates[0].off.pairings):
        cells = []
        for replicate in replicates:
            off = replicate.off.outcomes[matchup_index]
            ro = replicate.read_only.outcomes[matchup_index]
            cells.append(
                {
                    "replicate": replicate.label,
                    "application_seed": int(replicate.off.config["seed"]),
                    "off_won": off,
                    "read_only_won": ro,
                    "effect": ro - off,
                }
            )
        pair_table.append(
            {
                "matchup_index": matchup_index,
                "player_team_idx": pairing[0],
                "opponent_team_idx": pairing[1],
                "cells": cells,
            }
        )

    return {
        "schema_version": 1,
        "validation": {
            "status": "passed",
            "n_replicates": len(replicates),
            "n_pairs": n_pairs,
        },
        "replicates": per_replicate,
        "pooled": {
            "off_wins": sum(row["off_wins"] for row in per_replicate),
            "read_only_wins": sum(row["read_only_wins"] for row in per_replicate),
            "read_only_win_off_loss": b,
            "read_only_loss_off_win": c,
            "paired_net_wins": b - c,
            "paired_delta_pp": round(delta_pp, 4),
            "cluster_t_ci95_pp_conditional": [
                round(t_low, 4),
                round(t_high, 4),
            ],
            "matchup_bootstrap_ci95_pp_conditional": [
                round(boot_low, 4),
                round(boot_high, 4),
            ],
            "bootstrap_samples": bootstrap_samples,
            "bootstrap_seed": bootstrap_seed,
            "inference_scope": inference["conditioning"],
            "pooled_mcnemar_omitted_reason": (
                "the same 30 matchups repeat across execution blocks"
            ),
            "leave_one_replicate_out": leave_one_out,
        },
        "pair_table": pair_table,
        "secondary": secondary,
        "gates": {
            "conditional_development_set_superiority": conditional_superiority,
            "parse_failures_non_worse": parse_gate,
            "action_fallbacks_non_worse": fallback_gate,
            "total_tokens_within_pct": {
                "threshold": max_token_regression_pct,
                "passed": token_gate,
            },
            "in_turn_graph_calls_within_pct": {
                "threshold": max_call_regression_pct,
                "passed": call_gate,
            },
            "elapsed_time_within_pct": {
                "threshold": max_time_regression_pct,
                "passed": time_gate,
            },
            "engineering": engineering,
            "progress_to_fresh_holdout": progress_to_holdout,
            "global_default_on": False,
            "decision": decision,
        },
        "limitations": [
            "application seed does not seed Ollama model sampling",
            "the same 30 dynamic-v2 matchups repeat across replicates",
            "dynamic-v2 is a development set, not a fresh final holdout",
            "three execution blocks cannot estimate run/time/model-cluster variance",
            "AB/BA/AB order is unbalanced and cannot identify temporal order effects",
        ],
    }


def _print_report(report: dict[str, Any]) -> None:
    print("replicate  seed  off  read_only  RO+/RO-  delta(pp)  exact-p")
    for row in report["replicates"]:
        print(
            f"{row['label']:<10} {row['application_seed']:>4}  "
            f"{row['off_wins']:>3}  {row['read_only_wins']:>9}  "
            f"{row['read_only_win_off_loss']:>3}/{row['read_only_loss_off_win']:<3}  "
            f"{row['paired_delta_pp']:>9.2f}  {row['mcnemar_exact_p']:.6f}"
        )
    pooled = report["pooled"]
    t_ci = pooled["cluster_t_ci95_pp_conditional"]
    boot_ci = pooled["matchup_bootstrap_ci95_pp_conditional"]
    print()
    print(
        f"pooled: off={pooled['off_wins']} read_only={pooled['read_only_wins']} "
        f"discordant={pooled['read_only_win_off_loss']}/"
        f"{pooled['read_only_loss_off_win']} "
        f"delta={pooled['paired_delta_pp']:+.2f}pp "
        f"conditional_t_CI95=[{t_ci[0]:+.2f}, {t_ci[1]:+.2f}]pp "
        f"conditional_boot_CI95=[{boot_ci[0]:+.2f}, {boot_ci[1]:+.2f}]pp"
    )
    print(
        f"decision: {report['gates']['decision']} "
        f"(global_default_on={report['gates']['global_default_on']})"
    )


def build_report(
    root: Path,
    *,
    expected_replicates: int,
    expected_battles: int,
    expected_manifest_hash: str,
    expected_memory_hash: str,
    expected_commit: str,
    expected_application_seeds: Sequence[int],
    bootstrap_samples: int,
    bootstrap_seed: int,
    max_token_regression_pct: float,
    max_call_regression_pct: float,
    max_time_regression_pct: float,
) -> dict[str, Any]:
    replicates: list[ReplicateData] = []
    for label, off_path, ro_path in discover_result_pairs(root):
        off = load_run(
            off_path,
            "off",
            expected_battles=expected_battles,
            expected_manifest_hash=expected_manifest_hash,
            expected_commit=expected_commit,
        )
        read_only = load_run(
            ro_path,
            "read_only",
            expected_battles=expected_battles,
            expected_manifest_hash=expected_manifest_hash,
            expected_memory_hash=expected_memory_hash,
            expected_commit=expected_commit,
        )
        replicates.append(ReplicateData(label, off, read_only))
    validate_replicates(
        replicates,
        expected_replicates=expected_replicates,
        expected_application_seeds=expected_application_seeds,
    )
    report = analyze_replicates(
        replicates,
        bootstrap_samples=bootstrap_samples,
        bootstrap_seed=bootstrap_seed,
        max_token_regression_pct=max_token_regression_pct,
        max_call_regression_pct=max_call_regression_pct,
        max_time_regression_pct=max_time_regression_pct,
    )
    report["experiment_root"] = str(root.resolve())
    report["contract"] = {
        "expected_commit": expected_commit,
        "expected_manifest_hash": expected_manifest_hash,
        "expected_memory_hash": expected_memory_hash,
        "expected_application_seeds": list(expected_application_seeds),
        "expected_battles_per_condition": expected_battles,
        "inference": {
            "scope": "conditional_on_execution_blocks",
            "cluster": "matchup_id",
            "bootstrap_samples": bootstrap_samples,
            "bootstrap_seed": bootstrap_seed,
            "pooled_mcnemar": False,
        },
        "engineering_thresholds": {
            "parse_failure_delta_max": 0,
            "total_token_regression_pct_max": max_token_regression_pct,
            "in_turn_graph_call_regression_pct_max": max_call_regression_pct,
            "elapsed_time_regression_pct_max": max_time_regression_pct,
        },
    }
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root", type=Path, help="EXP root containing rep-* dirs")
    parser.add_argument("--expected-replicates", type=int, default=3)
    parser.add_argument("--expected-battles", type=int, default=30)
    parser.add_argument("--expected-manifest-hash", required=True)
    parser.add_argument("--expected-memory-hash", required=True)
    parser.add_argument("--expected-commit", required=True)
    parser.add_argument(
        "--expected-application-seeds", type=int, nargs="+", default=(42, 7, 99)
    )
    parser.add_argument("--bootstrap-samples", type=int, default=100_000)
    parser.add_argument("--bootstrap-seed", type=int, default=740_074)
    parser.add_argument("--max-token-regression-pct", type=float, default=5.0)
    parser.add_argument("--max-call-regression-pct", type=float, default=5.0)
    parser.add_argument("--max-time-regression-pct", type=float, default=10.0)
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="report JSON path (default: <root>/analysis.json)",
    )
    args = parser.parse_args(argv)
    if not args.root.is_dir():
        print(f"error: experiment root does not exist: {args.root}", file=sys.stderr)
        return 2
    try:
        report = build_report(
            args.root,
            expected_replicates=args.expected_replicates,
            expected_battles=args.expected_battles,
            expected_manifest_hash=args.expected_manifest_hash,
            expected_memory_hash=args.expected_memory_hash,
            expected_commit=args.expected_commit,
            expected_application_seeds=args.expected_application_seeds,
            bootstrap_samples=args.bootstrap_samples,
            bootstrap_seed=args.bootstrap_seed,
            max_token_regression_pct=args.max_token_regression_pct,
            max_call_regression_pct=args.max_call_regression_pct,
            max_time_regression_pct=args.max_time_regression_pct,
        )
    except AnalysisError as exc:
        print(f"validation failed: {exc}", file=sys.stderr)
        return 2
    output = args.out or args.root / "analysis.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    _print_report(report)
    print(f"report: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
