#!/usr/bin/env python3
"""Analyze the frozen AgenticSTS M4-vs-M1 evolution evaluation."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Mapping

from pokechamp.memory.evaluation import (
    BOOTSTRAP_SAMPLES,
    BOOTSTRAP_SEED,
    EvolutionAnalysisError,
    analyze_agenticsts_evolution,
    load_result_records,
    validate_results_against_schedule,
)
from pokechamp.memory.evolution.artifacts import (
    canonical_json_bytes,
    sha256_bytes,
    sha256_file,
)


PROTOCOL_SCHEMA = "pokechamp-agenticsts-protocol-v1"
COMPLETE_SCHEMA = "pokechamp-agenticsts-protocol-complete-v1"
ANALYSIS_CONTRACT_FILES = (
    "pokechamp/memory/evaluation.py",
    "scripts/exp/analyze_agenticsts_evolution.py",
)
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _analysis_source_sha256() -> str:
    digest = hashlib.sha256()
    for relative in ANALYSIS_CONTRACT_FILES:
        path = PROJECT_ROOT / relative
        if not path.is_file() or path.is_symlink():
            raise EvolutionAnalysisError(f"analysis contract file missing: {path}")
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _read_json_object(path: Path, label: str) -> tuple[Path, Mapping[str, Any]]:
    if path.is_symlink():
        raise EvolutionAnalysisError(f"{label} must be a regular immutable file")
    try:
        resolved = path.resolve(strict=True)
        value = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvolutionAnalysisError(f"cannot read {label}: {exc}") from exc
    if not resolved.is_file() or not isinstance(value, Mapping):
        raise EvolutionAnalysisError(f"{label} must be a JSON object")
    return resolved, value


def _digest(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise EvolutionAnalysisError(f"{field} must be a SHA-256 digest")
    normalized = value.removeprefix("sha256:")
    if len(normalized) != 64 or any(
        character not in "0123456789abcdef" for character in normalized
    ):
        raise EvolutionAnalysisError(f"{field} must be a SHA-256 digest")
    return normalized


def _recorded_path(value: Any, field: str) -> Path:
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        raise EvolutionAnalysisError(f"{field} must be an absolute path")
    return Path(value).resolve(strict=False)


def load_analysis_contract(
    *,
    results_path: Path,
    schedule_path: Path,
    complete_path: Path,
    protocol_path: Path,
) -> dict[str, Any]:
    """Verify the immutable completion chain used by promotion analysis."""

    if results_path.is_symlink() or schedule_path.is_symlink():
        raise EvolutionAnalysisError(
            "normalized results and schedule must be regular immutable files"
        )
    try:
        results = results_path.resolve(strict=True)
        schedule_file = schedule_path.resolve(strict=True)
    except OSError as exc:
        raise EvolutionAnalysisError(f"analysis input is missing: {exc}") from exc
    if not results.is_file() or not schedule_file.is_file():
        raise EvolutionAnalysisError("analysis inputs must be regular files")

    _, protocol = _read_json_object(protocol_path, "protocol.json")
    _, complete = _read_json_object(complete_path, "complete.json")
    if (
        protocol.get("schema") != PROTOCOL_SCHEMA
        or protocol.get("immutable") is not True
    ):
        raise EvolutionAnalysisError("protocol.json has an invalid immutable schema")
    if (
        complete.get("schema") != COMPLETE_SCHEMA
        or complete.get("status") != "complete"
    ):
        raise EvolutionAnalysisError("complete.json does not certify completion")
    if (
        complete.get("completed_jobs") != 326
        or complete.get("live_battles") != 326
        or complete.get("live_processes") != 317
    ):
        raise EvolutionAnalysisError("complete.json has invalid protocol counts")

    protocol_digest = sha256_bytes(canonical_json_bytes(protocol))
    if _digest(complete.get("protocol_sha256"), "complete protocol_sha256") != (
        protocol_digest
    ):
        raise EvolutionAnalysisError("complete.json protocol hash differs")

    if _recorded_path(complete.get("normalized_results"), "normalized_results") != (
        results
    ):
        raise EvolutionAnalysisError("complete.json names different normalized results")
    if _digest(
        complete.get("normalized_results_sha256"),
        "normalized_results_sha256",
    ) != sha256_file(results):
        raise EvolutionAnalysisError(
            "normalized results digest differs from complete.json"
        )

    if _recorded_path(protocol.get("schedule_path"), "protocol schedule_path") != (
        schedule_file
    ):
        raise EvolutionAnalysisError("protocol.json names a different schedule")
    if protocol.get("schedule_total_jobs") != 326:
        raise EvolutionAnalysisError("protocol schedule count must be 326")
    if _digest(
        protocol.get("schedule_file_sha256"), "protocol schedule_file_sha256"
    ) != sha256_file(schedule_file):
        raise EvolutionAnalysisError("schedule file digest differs from protocol.json")
    try:
        schedule = json.loads(schedule_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvolutionAnalysisError(f"cannot read frozen schedule: {exc}") from exc
    if not isinstance(schedule, Mapping):
        raise EvolutionAnalysisError("frozen schedule must be a JSON object")
    if _digest(protocol.get("schedule_sha256"), "protocol schedule_sha256") != (
        sha256_bytes(canonical_json_bytes(schedule))
    ):
        raise EvolutionAnalysisError(
            "canonical schedule digest differs from protocol.json"
        )

    refs = complete.get("snapshot_refs")
    expected_refs = {"P0", *(f"lineage-{lineage}:S30" for lineage in (1, 2, 3))}
    if not isinstance(refs, Mapping) or set(refs) != expected_refs:
        raise EvolutionAnalysisError("complete.json snapshot refs are incomplete")
    p0_hash = _digest(refs.get("P0"), "snapshot_refs.P0")
    if p0_hash != _digest(protocol.get("p0_hash"), "protocol p0_hash"):
        raise EvolutionAnalysisError("complete.json P0 differs from protocol.json")
    s30_hashes = {
        lineage: _digest(
            refs.get(f"lineage-{lineage}:S30"),
            f"snapshot_refs.lineage-{lineage}:S30",
        )
        for lineage in (1, 2, 3)
    }
    return {
        "schedule": dict(schedule),
        "schedule_file_sha256": sha256_file(schedule_file),
        "schedule_sha256": sha256_bytes(canonical_json_bytes(schedule)),
        "p0_hash": p0_hash,
        "s30_hashes": s30_hashes,
        "protocol_sha256": protocol_digest,
        "normalized_results_sha256": sha256_file(results),
    }


def _parse_lineage_hashes(values: list[str]) -> dict[int, str] | None:
    if not values:
        return None
    result = {}
    for value in values:
        try:
            raw_lineage, digest = value.split("=", 1)
            lineage = int(raw_lineage)
        except (ValueError, TypeError) as exc:
            raise EvolutionAnalysisError(
                f"invalid --expected-s30-hash {value!r}; use LINEAGE=HASH"
            ) from exc
        if lineage not in (1, 2, 3) or not digest:
            raise EvolutionAnalysisError(
                f"invalid --expected-s30-hash {value!r}; use lineage 1, 2, or 3"
            )
        result[lineage] = digest
    if set(result) != {1, 2, 3}:
        raise EvolutionAnalysisError("expected S30 hashes must cover lineages 1, 2, 3")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0], allow_abbrev=False
    )
    parser.add_argument("results", type=Path, help="normalized JSON/JSONL results")
    parser.add_argument(
        "--schedule",
        type=Path,
        required=True,
        help="frozen 326-job schedule; every planned result is required",
    )
    parser.add_argument(
        "--complete",
        type=Path,
        required=True,
        help="controller complete.json binding results and final snapshot refs",
    )
    parser.add_argument(
        "--protocol",
        type=Path,
        required=True,
        help="controller protocol.json whose canonical hash is in complete.json",
    )
    parser.add_argument("--bootstrap-samples", type=int, default=BOOTSTRAP_SAMPLES)
    parser.add_argument("--bootstrap-seed", type=int, default=BOOTSTRAP_SEED)
    parser.add_argument("--max-token-regression-pct", type=float, default=5.0)
    parser.add_argument("--max-call-regression-pct", type=float, default=5.0)
    parser.add_argument("--max-time-regression-pct", type=float, default=10.0)
    parser.add_argument("--expected-p0-hash", default=None)
    parser.add_argument(
        "--expected-s30-hash",
        action="append",
        default=[],
        metavar="LINEAGE=HASH",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="report path (default: <results>.analysis.json)",
    )
    args = parser.parse_args(argv)

    registered_analysis = (
        args.bootstrap_samples == BOOTSTRAP_SAMPLES
        and args.bootstrap_seed == BOOTSTRAP_SEED
        and args.max_token_regression_pct == 5.0
        and args.max_call_regression_pct == 5.0
        and args.max_time_regression_pct == 10.0
    )
    if not registered_analysis:
        parser.error(
            "promotion analysis requires 100000 bootstrap samples, seed 20260714, "
            "and token/call/time thresholds 5/5/10"
        )

    try:
        contract = load_analysis_contract(
            results_path=args.results,
            schedule_path=args.schedule,
            complete_path=args.complete,
            protocol_path=args.protocol,
        )
        records = load_result_records(args.results)
        supplied_s30 = _parse_lineage_hashes(args.expected_s30_hash)
        supplied_p0 = (
            _digest(args.expected_p0_hash, "--expected-p0-hash")
            if args.expected_p0_hash is not None
            else None
        )
        if supplied_p0 is not None and supplied_p0 != contract["p0_hash"]:
            raise EvolutionAnalysisError(
                "--expected-p0-hash differs from complete.json"
            )
        if supplied_s30 is not None:
            normalized_supplied_s30 = {
                lineage: _digest(value, f"--expected-s30-hash lineage {lineage}")
                for lineage, value in supplied_s30.items()
            }
            if normalized_supplied_s30 != contract["s30_hashes"]:
                raise EvolutionAnalysisError(
                    "--expected-s30-hash differs from complete.json"
                )
        schedule = contract["schedule"]
        validate_results_against_schedule(records, schedule)
        report = analyze_agenticsts_evolution(
            records,
            bootstrap_samples=args.bootstrap_samples,
            bootstrap_seed=args.bootstrap_seed,
            max_token_regression_pct=args.max_token_regression_pct,
            max_call_regression_pct=args.max_call_regression_pct,
            max_time_regression_pct=args.max_time_regression_pct,
            expected_p0_hash=contract["p0_hash"],
            expected_s30_hashes=contract["s30_hashes"],
        )
        analysis_contract = {
            "schema": "pokechamp-agenticsts-analysis-contract-v1",
            "protocol_sha256": contract["protocol_sha256"],
            "normalized_results_sha256": contract["normalized_results_sha256"],
            "schedule_file_sha256": contract["schedule_file_sha256"],
            "schedule_sha256": contract["schedule_sha256"],
            "p0_hash": contract["p0_hash"],
            "s30_hashes": {
                str(lineage): digest
                for lineage, digest in sorted(contract["s30_hashes"].items())
            },
            "analysis_source_files": list(ANALYSIS_CONTRACT_FILES),
            "analysis_source_sha256": _analysis_source_sha256(),
            "bootstrap_samples": args.bootstrap_samples,
            "bootstrap_seed": args.bootstrap_seed,
            "max_token_regression_pct": args.max_token_regression_pct,
            "max_call_regression_pct": args.max_call_regression_pct,
            "max_time_regression_pct": args.max_time_regression_pct,
        }
        analysis_contract["identity_sha256"] = sha256_bytes(
            canonical_json_bytes(analysis_contract)
        )
        report["analysis_contract"] = analysis_contract
    except (OSError, json.JSONDecodeError, EvolutionAnalysisError, ValueError) as exc:
        print(f"analysis failed: {exc}", file=sys.stderr)
        return 2

    output = args.out or args.results.with_suffix(".analysis.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    primary = report["primary"]
    ci = primary["two_way_cluster_bootstrap_ci95_pp"]
    print(
        f"M4-M1={primary['delta_pp']:+.2f}pp "
        f"two-way-CI95=[{ci[0]:+.2f}, {ci[1]:+.2f}]pp"
    )
    for lineage in report["per_lineage"]:
        print(
            f"lineage {lineage['lineage']} seed={lineage['seed']}: "
            f"delta={lineage['delta_pp']:+.2f}pp "
            f"discordant={lineage['M4_win_M1_nonwin']}/"
            f"{lineage['M4_nonwin_M1_win']} "
            f"exact-p={lineage['mcnemar_exact_p']:.6f}"
        )
    print(
        f"decision={report['gates']['decision']} "
        f"promotion={report['gates']['promotion']}"
    )
    print(f"report: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
