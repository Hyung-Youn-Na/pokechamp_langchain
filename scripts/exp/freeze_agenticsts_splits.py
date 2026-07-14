#!/usr/bin/env python3
"""Freeze content-addressed AgenticSTS TRAIN/DEV/HOLDOUT team splits.

The command scans the complete Metamon pool, records raw-file and canonical
packed-team SHA-256 identities, excludes protected sources, assigns five
dynamic-score rank quintiles, and samples 6/1/6 teams per quintile for each
role with seed 20260714.  It validates all 130 selected teams with the vendored
Showdown validator by default and writes immutable v3 manifests plus the exact
326-assignment experiment schedule.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

from poke_env.data.download import LATEST_TEAMS_REVISION
from poke_env.player.team_util import _numeric_team_sort, get_metamon_teams
from pokechamp.memory.evaluation import build_agenticsts_schedule
from pokechamp.memory.splits import (
    DYNAMIC_V2_MANIFEST_NAME,
    DYNAMIC_V2_MANIFEST_SHA256,
    DYNAMIC_V2_PACKED_SET_SHA256,
    DYNAMIC_V2_PACKED_SHA256,
    DYNAMIC_V2_TEAM_COUNT,
    FREEZE_CONTRACT_FILES,
    ROLES,
    SPLITS,
    SPLIT_SEED,
    SplitFreezeError,
    allocate_showdown_legal_splits,
    allocate_stratified_splits,
    assign_rank_quintiles,
    build_authoring_protected_ledger,
    build_protected_ledger,
    build_v3_manifest,
    canonical_json_bytes,
    normalize_sha256,
    packed_hash_set_sha256,
    pool_ledger_bytes,
    scan_team_pool,
    sha256_bytes,
    showdown_node_runtime_identity,
    showdown_runtime_sha256,
    write_immutable,
)
from scripts.exp.select_dynamic_teams import score_team


DEFAULT_DYNAMIC_V2 = Path(".temp/experiments/fixed-baselines/manifests/dynamic-v2.json")
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _freeze_contract_sha256() -> str:
    digest = hashlib.sha256()
    for relative in sorted(FREEZE_CONTRACT_FILES):
        path = PROJECT_ROOT / relative
        if not path.is_file() or path.is_symlink():
            raise SplitFreezeError(f"freeze contract file is unavailable: {path}")
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return "sha256:" + digest.hexdigest()


def _protected_manifest(
    path: Path,
    *,
    records_by_index: dict[int, Any],
    battle_format: str,
    set_name: str,
) -> tuple[dict[str, Any], set[str]]:
    raw = path.read_bytes()
    raw_sha256 = sha256_bytes(raw)
    if (
        path.name == DYNAMIC_V2_MANIFEST_NAME
        and raw_sha256 != DYNAMIC_V2_MANIFEST_SHA256
    ):
        raise SplitFreezeError("the registered dynamic-v2 manifest digest differs")
    try:
        manifest = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SplitFreezeError(f"invalid protected manifest {path}: {exc}") from exc
    if manifest.get("battle_format") != battle_format:
        raise SplitFreezeError(f"protected manifest format differs: {path}")
    hashes: set[str] = set()
    for role in ROLES:
        side = manifest.get(role) or {}
        if side.get("set") != set_name:
            raise SplitFreezeError(
                f"protected manifest {role}.set differs from {set_name}: {path}"
            )
        if manifest.get("version") == 3:
            for team in side.get("teams") or []:
                hashes.add(normalize_sha256(team.get("packed_sha256")))
        else:
            for raw_index in side.get("indices") or []:
                index = int(raw_index)
                if index not in records_by_index:
                    raise SplitFreezeError(
                        f"protected pool index {index} is unavailable: {path}"
                    )
                hashes.add(records_by_index[index].packed_sha256)
    return (
        {
            "kind": "fixed_team_manifest",
            "name": path.name,
            "manifest_sha256": raw_sha256,
            "protected_team_count": len(hashes),
            "protected_packed_sha256": sorted(hashes),
            "protected_packed_set_sha256": packed_hash_set_sha256(hashes),
        },
        hashes,
    )


def _artifact_entry(data: bytes) -> dict[str, Any]:
    return {"sha256": sha256_bytes(data), "bytes": len(data)}


def _showdown_commit(showdown_dir: Path) -> str:
    completed = subprocess.run(
        ["git", "-C", str(showdown_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    commit = completed.stdout.strip()
    if len(commit) != 40:
        raise SplitFreezeError("vendored Showdown commit is not a full SHA")
    return commit


def _build_showdown(showdown_dir: Path) -> None:
    """Compile the exact dist tree used by validation and the live server."""

    try:
        with socket.create_connection(("127.0.0.1", 8000), timeout=0.25):
            raise SplitFreezeError(
                "stop the port-8000 Showdown server before freezing/building"
            )
    except (ConnectionRefusedError, TimeoutError, OSError):
        pass
    completed = subprocess.run(
        ["node", "build"],
        cwd=showdown_dir,
        check=False,
        capture_output=True,
        text=True,
        timeout=10 * 60,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise SplitFreezeError(f"Pokemon Showdown build failed: {detail}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0], allow_abbrev=False
    )
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--battle-format", default="gen9ou")
    parser.add_argument("--set", dest="set_name", default="modern_replays")
    parser.add_argument("--dataset-revision", default=LATEST_TEAMS_REVISION)
    parser.add_argument("--seed", type=int, default=SPLIT_SEED)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument(
        "--protect-manifest",
        type=Path,
        action="append",
        default=[],
        help="Existing manifest whose packed teams must be excluded (repeatable).",
    )
    parser.add_argument(
        "--protect-packed-sha",
        action="append",
        default=[],
        help="Additional P0/source packed SHA-256 to protect (repeatable).",
    )
    parser.add_argument(
        "--p0-audit",
        default=None,
        help="Audited explanation for P0 authoring-team provenance.",
    )
    parser.add_argument(
        "--p0-audit-file",
        type=Path,
        default=Path("pokechamp/memory/seed/gen9ou-v2/audit.json"),
        help="Audited P0 bundle metadata used to bind team provenance.",
    )
    parser.add_argument(
        "--showdown-dir",
        type=Path,
        default=Path("pokemon-showdown"),
    )
    parser.add_argument(
        "--validate-showdown",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Run the real vendored `validate-team` command for all selections.",
    )
    args = parser.parse_args(argv)

    try:
        if args.dataset_revision != LATEST_TEAMS_REVISION:
            raise SplitFreezeError(
                "the registered pilot requires the latest declared team revision "
                f"{LATEST_TEAMS_REVISION!r}"
            )
        team_set = get_metamon_teams(
            args.battle_format,
            args.set_name,
            version=args.dataset_revision,
        )
        files = _numeric_team_sort(team_set.team_files)
        records = assign_rank_quintiles(
            scan_team_pool(team_set, files, score_team, workers=args.workers)
        )
        records_by_index = {record.pool_index: record for record in records}

        protected_paths = list(args.protect_manifest)
        if DEFAULT_DYNAMIC_V2.is_file():
            if DEFAULT_DYNAMIC_V2.resolve() not in {
                path.resolve() for path in protected_paths
            }:
                protected_paths.append(DEFAULT_DYNAMIC_V2)
        elif not any("dynamic-v2" in path.name for path in protected_paths):
            raise SplitFreezeError(
                "the prior dynamic-v2 manifest must be explicitly protected"
            )
        protected_hashes = {
            normalize_sha256(value) for value in args.protect_packed_sha
        }
        p0_audit_raw = args.p0_audit_file.read_bytes()
        p0_audit_value = json.loads(p0_audit_raw)
        provenance = p0_audit_value.get("source_team_provenance")
        if (
            p0_audit_value.get("schema") != "pokechamp-p0-audit-v1"
            or not isinstance(provenance, dict)
            or provenance.get("status") != "no_team_derived_active_records"
            or provenance.get("legacy_source_status") != "unavailable"
            or provenance.get("active_record_team_fingerprints") != []
        ):
            raise SplitFreezeError(
                "P0 audit must certify no team-derived active records"
            )
        p0_detail = args.p0_audit or str(provenance.get("detail", ""))
        if not p0_detail:
            raise SplitFreezeError("P0 team-provenance audit detail is empty")
        protected_sources = [
            {
                "kind": "p0_team_provenance_audit",
                "name": args.p0_audit_file.name,
                "audit_sha256": sha256_bytes(p0_audit_raw),
                "audit_content_sha256": sha256_bytes(
                    canonical_json_bytes(p0_audit_value, newline=False)
                ),
                "status": provenance["status"],
            }
        ]
        for path in protected_paths:
            source, hashes = _protected_manifest(
                path,
                records_by_index=records_by_index,
                battle_format=args.battle_format,
                set_name=args.set_name,
            )
            protected_sources.append(source)
            protected_hashes.update(hashes)
        dynamic_sources = [
            source
            for source in protected_sources
            if source.get("name") == DYNAMIC_V2_MANIFEST_NAME
        ]
        if (
            len(dynamic_sources) != 1
            or dynamic_sources[0].get("manifest_sha256") != DYNAMIC_V2_MANIFEST_SHA256
            or dynamic_sources[0].get("protected_team_count") != DYNAMIC_V2_TEAM_COUNT
            or dynamic_sources[0].get("protected_packed_set_sha256")
            != DYNAMIC_V2_PACKED_SET_SHA256
            or set(dynamic_sources[0].get("protected_packed_sha256", ()))
            != set(DYNAMIC_V2_PACKED_SHA256)
        ):
            raise SplitFreezeError(
                "the exact 60-team dynamic-v2 source must be protected"
            )

        protected_ledger = build_protected_ledger(
            protected_sources,
            protected_hashes,
            p0_audit=p0_detail,
        )
        protected_bytes = canonical_json_bytes(protected_ledger)
        protected_hash = sha256_bytes(protected_bytes)
        _build_showdown(args.showdown_dir.resolve())
        showdown_commit = _showdown_commit(args.showdown_dir.resolve())
        showdown_runtime_hash = showdown_runtime_sha256(args.showdown_dir.resolve())
        node_runtime = showdown_node_runtime_identity(args.showdown_dir.resolve())
        if args.validate_showdown:
            (
                allocation,
                validation,
                selection_rejections,
                selection_iterations,
            ) = allocate_showdown_legal_splits(
                records,
                protected_packed_sha256=protected_hashes,
                seed=args.seed,
                battle_format=args.battle_format,
                showdown_dir=args.showdown_dir.resolve(),
            )
            legality = {
                "schema": "pokechamp-showdown-legality-v1",
                "validator": "vendored-pokemon-showdown-validate-team",
                "pokemon_showdown_commit": showdown_commit,
                "pokemon_showdown_runtime_sha256": showdown_runtime_hash,
                "node_runtime": node_runtime,
                "battle_format": args.battle_format,
                "status": "passed",
                "teams": validation,
                "selection_iterations": selection_iterations,
                "selection_rejections": selection_rejections,
            }
        else:
            allocation = allocate_stratified_splits(
                records,
                protected_packed_sha256=protected_hashes,
                seed=args.seed,
            )
            selection_rejections = {}
            selection_iterations = 1
            selected_hashes = sorted(
                record.packed_sha256
                for split in SPLITS
                for role in ROLES
                for record in allocation[split][role]
            )
            legality = {
                "schema": "pokechamp-showdown-legality-v1",
                "validator": "not-run",
                "pokemon_showdown_commit": showdown_commit,
                "pokemon_showdown_runtime_sha256": showdown_runtime_hash,
                "node_runtime": node_runtime,
                "battle_format": args.battle_format,
                "status": "not_run",
                "selection_iterations": selection_iterations,
                "selection_rejections": selection_rejections,
                "teams": {
                    digest: {"valid": None, "detail": "validation disabled"}
                    for digest in selected_hashes
                },
            }

        selected_hashes = sorted(
            record.packed_sha256
            for split in SPLITS
            for role in ROLES
            for record in allocation[split][role]
        )

        pool_bytes = pool_ledger_bytes(records)
        pool_hash = sha256_bytes(pool_bytes)
        resolved_dataset_revision = f"{args.dataset_revision}@{pool_hash}"
        manifests = {
            split: build_v3_manifest(
                split=split,
                allocation=allocation[split],
                battle_format=args.battle_format,
                set_name=args.set_name,
                dataset_revision=resolved_dataset_revision,
                pool_size=len(records),
                pool_ledger_sha256=pool_hash,
                protected_ledger_sha256=protected_hash,
                seed=args.seed,
            )
            for split in SPLITS
        }
        schedule = build_agenticsts_schedule(
            manifests["train"], manifests["dev"], manifests["holdout"]
        )
        authoring_protected_ledger = build_authoring_protected_ledger(
            protected_ledger,
            {split: manifests[split] for split in ("dev", "holdout")},
            prior_ledger_sha256=protected_hash,
        )
        authoring_protected_bytes = canonical_json_bytes(authoring_protected_ledger)

        artifacts = {
            "pool_ledger.jsonl": pool_bytes,
            "protected_ledger.json": protected_bytes,
            "authoring_protected_ledger.json": authoring_protected_bytes,
            "showdown_legality.json": canonical_json_bytes(legality),
            **{
                f"{split}.manifest.json": canonical_json_bytes(manifest)
                for split, manifest in manifests.items()
            },
            "schedule.json": canonical_json_bytes(schedule),
        }
        artifact_manifest = {
            "schema": "pokechamp-agenticsts-frozen-data-v1",
            "immutable": True,
            "battle_format": args.battle_format,
            "set": args.set_name,
            "dataset_revision": resolved_dataset_revision,
            "requested_dataset_revision": args.dataset_revision,
            "seed": args.seed,
            "pool_size": len(records),
            "protected_team_count": len(protected_hashes),
            "authoring_protected_team_count": len(
                authoring_protected_ledger["protected_team_fingerprints"]
            ),
            "authoring_protected_pairing_count": len(
                authoring_protected_ledger["protected_pairing_ids"]
            ),
            "selected_team_count": len(selected_hashes),
            "selected_unique_team_count": len(set(selected_hashes)),
            "schedule_jobs": schedule["total_jobs"],
            "showdown_validation": legality["status"],
            "showdown_selection_iterations": selection_iterations,
            "showdown_rejected_candidate_count": len(selection_rejections),
            "showdown_build": "node build",
            "pokemon_showdown_commit": showdown_commit,
            "pokemon_showdown_runtime_sha256": showdown_runtime_hash,
            "node_runtime": node_runtime,
            "freeze_contract": {
                "files": list(FREEZE_CONTRACT_FILES),
                "sha256": _freeze_contract_sha256(),
            },
            "artifacts": {
                name: _artifact_entry(data) for name, data in sorted(artifacts.items())
            },
        }
        artifacts["artifact_manifest.json"] = canonical_json_bytes(artifact_manifest)
        for name, data in artifacts.items():
            write_immutable(args.out_dir / name, data)
    except (OSError, subprocess.SubprocessError, SplitFreezeError, ValueError) as exc:
        print(f"freeze failed: {exc}", file=sys.stderr)
        return 2

    print(
        f"frozen {len(records)} pool teams, {len(protected_hashes)} protected, "
        f"{len(set(selected_hashes))} selected, {schedule['total_jobs']} jobs"
    )
    print(f"artifacts: {args.out_dir.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
