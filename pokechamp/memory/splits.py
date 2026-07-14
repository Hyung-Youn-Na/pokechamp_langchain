"""Deterministic, content-addressed team splits for memory evolution.

The historical fixed-team manifests identify teams by their position in a
downloaded Metamon pool.  Positions are convenient at runtime but are not a
stable identity: a different dataset revision can silently point the same
integer at different content.  This module freezes both the raw source file
and the canonical packed Showdown team, stratifies by a recorded score, and
allocates globally disjoint TRAIN/DEV/HOLDOUT teams.

It intentionally has no dependency on the writable memory implementation.
The evolution experiment can therefore audit and freeze its data before any
store authoring is enabled.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from poke_env.player.team_util import canonicalize_team_text


SPLIT_SEED = 20260714
SPLIT_COUNTS = {"train": 6, "dev": 1, "holdout": 6}
ROLES = ("player", "opponent")
SPLITS = ("train", "dev", "holdout")
QUINTILES = (1, 2, 3, 4, 5)
DYNAMIC_V2_MANIFEST_NAME = "dynamic-v2.json"
DYNAMIC_V2_MANIFEST_SHA256 = (
    "sha256:564353a6f58a7a3b2e9d01b9bf2ec03d48e25c3714779626d449ade61064ba8c"
)
DYNAMIC_V2_TEAM_COUNT = 60
DYNAMIC_V2_PACKED_SET_SHA256 = (
    "sha256:4eee338ff06a3f69f714940ac9f57aa631c4c337e6d7dbd67229928ffba2e93c"
)
DYNAMIC_V2_PACKED_SHA256 = (
    "sha256:0359e726be647e88d196500890fa7de483f06fd2ef14c5653be2ea64e10db659",
    "sha256:0444e9822c7aa979056c55d49f3689b7e1b3b940db45221b12a546bf75a5f6f8",
    "sha256:0760fe04a06ffd2a9dfd84fb8a3c8583c47b6b3f28036f641b0e12e8de3bdfd1",
    "sha256:08f2bc7a5201cf98c5fa0e2822f8197ad126ee1712fec4b679cd57880402e0af",
    "sha256:0d5294f262e137b4c7646bfedd51f2f03a1cb7e6842cb3d849034a6c87e81067",
    "sha256:1425466d0efce30cda417255f902085a219628eadf61abaeea33d6d2cc4bad94",
    "sha256:1694075d237e1325294da49e7a5e85496b4cca8c0c942294653346478669f825",
    "sha256:221a7799c491240094ff8de7d75dbead4dd4ca6fd72f3a2316e8990a4f8cba8d",
    "sha256:22d36df3f930b21eb7f37796d5d15f69026d1a38689f148b0c6e09d13efbe78e",
    "sha256:276351c72de957a316e387c9ee7cac4f428f3ad0ec185909da6ab1cce3e8c98c",
    "sha256:280a2988b6b88f6c8aba81655076bb741aa5f8b6cb693f1d2abb4873b3d91e15",
    "sha256:2e8a464d448c1bb14242489fa5e26400b618779646b66e3f5276f1d7c10ca626",
    "sha256:3697deb8be3e04840b2dbcb02f828e1cc2a9f354c00fb928a01bf0aacc2c06b4",
    "sha256:392d5718d92bcdad3a161de4cd08d2b60d2875e13dcc03b31ec60f89aba1a10d",
    "sha256:39b96d89b1e36e890508663bb0c41b27e6c7e41b1f4289cb9c493f19df869d7a",
    "sha256:3f2f96f1fbe881e40649a56236fddb8f74752e9e3f77d9272ca545e0afe1c5ab",
    "sha256:40dffc29880dc8d6218fe363f0f68381d7784e738a307a49b32293426f6b83c7",
    "sha256:4464bbf3e4ab35aa092aa55d85e493c28644d35bba209305e3a2705b58f74d98",
    "sha256:49998992480b201b74ea5968d1debda0f667755fda9c06b23d5689313ce17c42",
    "sha256:4e0595ec4c6ae2863339e50d57b319dfe304ca08acd2dd66f1d2f3c8c3f8b7e1",
    "sha256:550f88a1d320c08aee3bcab2a9f3808a4b32d857c2c2a1e5deafc38b6e7653bf",
    "sha256:57cc5c76702711459aa2eb2e8b18771d08e2268e1640edba156fdc9f2e3059b7",
    "sha256:58d588665e5f0bba2fa4d7fa0e74662f992858ce0cb054eecd2d54bbd2258697",
    "sha256:5d31784567608fc6f6cd3d239bbee8920bf11ead213cd1354265da09fe8702a5",
    "sha256:6090fe521becc19c888783d21646e25d6c70da4a7c80728a645b7e84149484ef",
    "sha256:61276ce9277048a41a6c92f74df0050cbb2b388c65c62e289ab3c16691ba94ab",
    "sha256:61a66fab8dbc9e9609360b6d0d77510c682ae4af2c276fb9617f867a6cd404b6",
    "sha256:6269f9dd575697d916008b408025365e91cc72970ad78ca0e44efc4cabd4f6fc",
    "sha256:62a0e5ac1e1d165b0827406891f8501f1a739958db88aeed98b6e4e78d6d310a",
    "sha256:842519f76ec84d51ea62e4f3e4bef0918053bf7309f2d553b67ab36c0df125ae",
    "sha256:8936b2992aa33197ee3ce7d3b0f6a35385a302878193da2bddcbd96a7b62ee83",
    "sha256:99d91e3e69a01e2bcf3b834b5fc1900d69d55ac2d2023672b786e26b48e53882",
    "sha256:9a90976f03beb886c61a6384e911602983f57cfb37853a3973f686d7ecfbae16",
    "sha256:a37c5a1e864dba71788ff1762eaf8b23d18a60fd678446ed7052c71fac4aa583",
    "sha256:ab4b5c2c9db3e38f8ba152adeff01e6bb139e3d6656a0e065b2f010c0e38c17f",
    "sha256:ac625ea320844b382c2597466a885ce860a8737b5ad05b14691a5335381e209a",
    "sha256:af79e75ca223f5b12e75c50df0268c80724c905ca63e1b22209b0629959454f9",
    "sha256:b682c73ce8d1930f07eecfdb4fe32e2cb974b050982f7f9c8828a5c2a13c6e97",
    "sha256:b95ae34cc455409518eaa57ba912843ca73aa9060d1066be3d29e75b4a4a4698",
    "sha256:bba58bbeeef2a80dc1ba1a7e251ff1a617abe6c48531068f6027d5ffe3801d4b",
    "sha256:c255425537f9705a615118e99887fb317779d2a17cc037897661d92aba54d612",
    "sha256:c4feb5501532f4e0460b6ad6e77d018ce3008b0d750b9a4cf6e7450536175754",
    "sha256:cd84e6a7e18ed15c03b082dc34b1ec8c560ea8021f407ca1fb1bcb57f3ee817b",
    "sha256:da8fc0427065df0afeb0656e1ae25f990d7228b3cfdb60f8b6b61029074007c3",
    "sha256:dba8e3569012388674fb2da68173066e54632d24be19497f15ba3bc4c99be2fa",
    "sha256:e62b5b51c0ba22a11b8fe92cf6df438cc2bc09e322e5182c170e7e40d9ef6349",
    "sha256:e6be76cf03dbc46e7b4a0b9f09fab8538e4e78db4ebed37d8d825827507c207b",
    "sha256:e76735fcbd9a7dc9fd7d5b064cc627d9c4e2e07b2be3b5470f690f469d302d41",
    "sha256:e8d60b953b70744207183fd17486cbf9d1e57200c9bfdfff0c8379d9f8fcefeb",
    "sha256:eb75fe7c5faaafbe861fcb0d7fdf71e530615cc92fd9a974c90a75815712130b",
    "sha256:ef6af938219aedcee133515804ac17bfced53a88f111533fcf7a71da6d197cb7",
    "sha256:f338e282da62ce0cb2db683956ec97cef3fb7d3656c7d5fbffccb46d3419d1c9",
    "sha256:f3ede35b47442cf20f8f5fcbc44279280f4939135d2cbc2929f354e06d6fe813",
    "sha256:f7feffefae11dd28f364fe90eeeeccdf3de3b2078f4b38f87095fd883fc97f9f",
    "sha256:f83b5ce26fcf11b478e7dc1a35bc00c0420b769070a47d9650483d1f58801414",
    "sha256:fa5a5075ecafcf26751f68953631b8d0ca8c68eeccea95ac1c03533df181a3ec",
    "sha256:faf5f26b0c2ea67d0f91fe42fa904fa474d0fc0cd00f4524c219cc6839387351",
    "sha256:fb175be590b5ff327b764d062e099a00d45a44180231c1d3c8ff1d5a3f201b53",
    "sha256:fe3a26fb85ed6e2d7e139c78ef493b5ac53bd71c7a017b306e8cdc0320c7cd08",
    "sha256:ff134e9756dbc13732125560efba23307d54403ee5e9a4c0ce7e4b0508b815d0",
)
FREEZE_CONTRACT_FILES = (
    "poke_env/data/download.py",
    "poke_env/player/team_util.py",
    "pokechamp/memory/splits.py",
    "scripts/exp/freeze_agenticsts_splits.py",
    "scripts/exp/select_dynamic_teams.py",
)
SHOWDOWN_RUNTIME_SERVER_FILES = (
    "config/config.js",
    "package-lock.json",
    "package.json",
    "pokemon-showdown",
)


class SplitFreezeError(ValueError):
    """The requested split cannot be frozen without weakening its contract."""


def showdown_runtime_files(showdown_dir: Path) -> tuple[Path, ...]:
    """Files actually loaded by the vendored validator/battle server."""

    root = showdown_dir.resolve()
    paths: set[Path] = set()
    for relative_root in (
        "dist/config",
        "dist/data",
        "dist/lib",
        "dist/server",
        "dist/sim",
    ):
        directory = root / relative_root
        if not directory.is_dir():
            raise SplitFreezeError(
                f"Showdown runtime directory is missing: {directory}"
            )
        paths.update(
            path
            for path in directory.rglob("*")
            if path.is_file() and not path.is_symlink() and path.suffix != ".map"
        )
    for relative in SHOWDOWN_RUNTIME_SERVER_FILES:
        path = root / relative
        if not path.is_file() or path.is_symlink():
            raise SplitFreezeError(f"Showdown runtime file is missing: {path}")
        paths.add(path)
    return tuple(sorted(paths))


def showdown_runtime_sha256(showdown_dir: Path) -> str:
    """Content hash of compiled mechanics, validator, server, and config."""

    root = showdown_dir.resolve()
    digest = hashlib.sha256()
    for path in showdown_runtime_files(root):
        relative = path.relative_to(root).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        digest.update(b"\0")
    return "sha256:" + digest.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def packed_hash_set_sha256(values: Iterable[str]) -> str:
    """Order-independent digest for an exact set of packed-team hashes."""

    digests = sorted(
        normalize_sha256(value).removeprefix("sha256:") for value in values
    )
    if len(digests) != len(set(digests)):
        raise SplitFreezeError("packed-team hash set contains duplicates")
    return sha256_bytes(("\n".join(digests) + "\n").encode("ascii"))


def normalize_sha256(value: str) -> str:
    text = str(value or "")
    digest = text.removeprefix("sha256:")
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise SplitFreezeError(f"invalid SHA-256 digest: {value!r}")
    return "sha256:" + digest


def canonical_json_bytes(value: Any, *, newline: bool = True) -> bytes:
    suffix = "\n" if newline else ""
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        + suffix
    ).encode("utf-8")


def showdown_node_runtime_identity(showdown_dir: Path) -> dict[str, str]:
    """Bind the Node executable and installed dependency graph used by L3."""

    root = showdown_dir.resolve()
    contaminated = {
        name: os.environ.get(name)
        for name in ("NODE_OPTIONS", "NODE_PATH")
        if os.environ.get(name)
    }
    if contaminated:
        raise SplitFreezeError(
            f"Node preload/search environment must be unset: {sorted(contaminated)}"
        )
    node = shutil.which("node")
    npm = shutil.which("npm")
    if not node or not npm:
        raise SplitFreezeError("Node.js and npm are required for Showdown")
    node_path = str(Path(node).resolve())
    npm_path = str(Path(npm).resolve())

    def run(command: list[str]) -> str:
        completed = subprocess.run(
            command,
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()
            raise SplitFreezeError(
                f"Node runtime identity command failed: {command!r}: {detail}"
            )
        return completed.stdout.strip()

    node_version = run([node_path, "--version"])
    npm_version = run([npm_path, "--version"])
    try:
        dependency_tree = json.loads(run([npm_path, "ls", "--json", "--all"]))
    except json.JSONDecodeError as exc:
        raise SplitFreezeError("npm dependency tree is not valid JSON") from exc
    package_json = root / "package.json"
    package_lock = root / "package-lock.json"
    if any(
        not path.is_file() or path.is_symlink() for path in (package_json, package_lock)
    ):
        raise SplitFreezeError("Showdown package manifests are unavailable")
    return {
        "node_executable": node_path,
        "node_version": node_version,
        "npm_executable": npm_path,
        "npm_version": npm_version,
        "package_json_sha256": sha256_bytes(package_json.read_bytes()),
        "package_lock_sha256": sha256_bytes(package_lock.read_bytes()),
        "npm_dependency_tree_sha256": sha256_bytes(
            canonical_json_bytes(dependency_tree, newline=False)
        ),
    }


@dataclass(frozen=True, slots=True)
class TeamRecord:
    """One immutable identity in a Metamon pool."""

    pool_index: int
    path: str
    file_sha256: str
    packed_sha256: str
    dynamic_score: float
    dynamic_detail: Mapping[str, Any]
    packed_team: str
    quintile: int = 0

    def ledger_dict(self) -> dict[str, Any]:
        return {
            "pool_index": self.pool_index,
            "path": self.path,
            "file_sha256": self.file_sha256,
            "packed_sha256": self.packed_sha256,
            "dynamic_score": self.dynamic_score,
            "dynamic_detail": dict(self.dynamic_detail),
            "quintile": self.quintile,
        }

    def manifest_dict(self) -> dict[str, Any]:
        return {
            "pool_index": self.pool_index,
            "path": self.path,
            "file_sha256": self.file_sha256,
            "packed_sha256": self.packed_sha256,
            "dynamic_score": self.dynamic_score,
            "quintile": self.quintile,
        }


ScoreFunction = Callable[[Sequence[Any]], tuple[float, Mapping[str, Any]]]


def _scan_one(
    team_set: Any,
    root: Path,
    score_fn: ScoreFunction,
    indexed_path: tuple[int, str],
) -> TeamRecord:
    pool_index, raw_path = indexed_path
    path = Path(raw_path)
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SplitFreezeError(f"team is not UTF-8: {path}") from exc
    packed, team = canonicalize_team_text(team_set, text)
    score, detail = score_fn(team)
    relative = os.path.relpath(path, root).replace(os.sep, "/")
    if relative.startswith("../") or relative == "..":
        raise SplitFreezeError(f"team path escapes pool root: {path}")
    return TeamRecord(
        pool_index=pool_index,
        path=relative,
        file_sha256=sha256_bytes(raw),
        packed_sha256=sha256_bytes(packed.encode("utf-8")),
        dynamic_score=float(score),
        dynamic_detail=dict(detail),
        packed_team=packed,
    )


def scan_team_pool(
    team_set: Any,
    files: Sequence[str],
    score_fn: ScoreFunction,
    *,
    workers: int = 1,
) -> list[TeamRecord]:
    """Parse, score, and hash every file in numeric pool order."""
    if not files:
        raise SplitFreezeError("team pool is empty")
    root = Path(team_set.team_file_dir).resolve()
    indexed = list(enumerate(files))
    if workers <= 1:
        records = [_scan_one(team_set, root, score_fn, item) for item in indexed]
    else:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            records = list(
                executor.map(
                    lambda item: _scan_one(team_set, root, score_fn, item), indexed
                )
            )
    if len({record.file_sha256 for record in records}) != len(records):
        raise SplitFreezeError("pool contains duplicate raw team files")
    if len({record.packed_sha256 for record in records}) != len(records):
        raise SplitFreezeError("pool contains duplicate canonical packed teams")
    return records


def assign_rank_quintiles(records: Sequence[TeamRecord]) -> list[TeamRecord]:
    """Assign equal-frequency score quintiles with a stable tie-break.

    Dynamic scores are discrete and many teams tie at a boundary.  Sorting by
    packed SHA and source path makes the boundary decision explicit and stable;
    every pool member receives exactly one quintile.
    """
    if len(records) < 5:
        raise SplitFreezeError("at least five teams are required for quintiles")
    ordered = sorted(
        records,
        key=lambda record: (
            record.dynamic_score,
            record.packed_sha256,
            record.path,
        ),
    )
    count = len(ordered)
    assigned = [
        replace(record, quintile=min(4, rank * 5 // count) + 1)
        for rank, record in enumerate(ordered)
    ]
    return sorted(assigned, key=lambda record: record.pool_index)


def allocate_stratified_splits(
    records: Sequence[TeamRecord],
    *,
    protected_packed_sha256: Iterable[str] = (),
    seed: int = SPLIT_SEED,
    split_counts: Mapping[str, int] = SPLIT_COUNTS,
) -> dict[str, dict[str, list[TeamRecord]]]:
    """Allocate 6/1/6 teams per quintile and role without any hash reuse."""
    if set(split_counts) != set(SPLITS):
        raise SplitFreezeError(f"split counts must define exactly {SPLITS}")
    if any(not isinstance(value, int) or value <= 0 for value in split_counts.values()):
        raise SplitFreezeError("all split counts must be positive integers")
    protected = {normalize_sha256(value) for value in protected_packed_sha256}
    eligible = [
        record
        for record in records
        if normalize_sha256(record.packed_sha256) not in protected
    ]
    if any(record.quintile not in QUINTILES for record in eligible):
        raise SplitFreezeError("rank quintiles must be assigned before allocation")

    result: dict[str, dict[str, list[TeamRecord]]] = {
        split: {role: [] for role in ROLES} for split in SPLITS
    }
    rng = random.Random(seed)
    required_per_quintile = len(ROLES) * sum(split_counts.values())
    for quintile in QUINTILES:
        candidates = sorted(
            (record for record in eligible if record.quintile == quintile),
            key=lambda record: (record.packed_sha256, record.path),
        )
        if len(candidates) < required_per_quintile:
            raise SplitFreezeError(
                f"quintile {quintile} has {len(candidates)} eligible teams; "
                f"need {required_per_quintile}"
            )
        rng.shuffle(candidates)
        cursor = 0
        # This order is part of the frozen contract and is recorded in each
        # manifest's allocation metadata.
        for role in ROLES:
            for split in SPLITS:
                take = split_counts[split]
                end = cursor + take
                result[split][role].extend(candidates[cursor:end])
                cursor = end

    selected = [
        record for split in SPLITS for role in ROLES for record in result[split][role]
    ]
    hashes = [normalize_sha256(record.packed_sha256) for record in selected]
    if len(hashes) != len(set(hashes)):
        raise AssertionError("split allocator reused a packed team")
    if set(hashes) & protected:
        raise AssertionError("split allocator selected a protected team")
    return result


def pool_ledger_bytes(records: Sequence[TeamRecord]) -> bytes:
    ordered = sorted(records, key=lambda record: record.pool_index)
    return b"".join(canonical_json_bytes(record.ledger_dict()) for record in ordered)


def build_protected_ledger(
    sources: Sequence[Mapping[str, Any]],
    protected_hashes: Iterable[str],
    *,
    p0_audit: str,
) -> dict[str, Any]:
    hashes = sorted({normalize_sha256(value) for value in protected_hashes})
    return {
        "schema": "pokechamp-protected-team-ledger-v1",
        "p0_audit": p0_audit,
        "sources": [dict(source) for source in sources],
        "protected_packed_sha256": hashes,
    }


def _nested_strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for child in value.values():
            yield from _nested_strings(child)
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        for child in value:
            yield from _nested_strings(child)


def _pairing_id(player_hash: str, opponent_hash: str) -> str:
    digest = hashlib.sha256(
        f"{normalize_sha256(player_hash)}>{normalize_sha256(opponent_hash)}".encode(
            "utf-8"
        )
    ).hexdigest()
    return f"matchup:{digest}"


def build_authoring_protected_ledger(
    prior_ledger: Mapping[str, Any],
    evaluation_manifests: Mapping[str, Mapping[str, Any]],
    *,
    prior_ledger_sha256: str,
) -> dict[str, Any]:
    """Protect all prior, DEV, and HOLDOUT identities from authoring.

    The output intentionally uses the generic keys consumed by
    ``ProtectedSplitLedger.from_mapping`` so the evolution orchestrator can
    reject either role's team, the exact pairing, or the frozen eval manifest
    before any post-battle update runs.
    """
    if set(evaluation_manifests) != {"dev", "holdout"}:
        raise SplitFreezeError("authoring ledger requires DEV and HOLDOUT manifests")

    prior_teams = set(
        _nested_strings(prior_ledger.get("protected_team_fingerprints", ()))
    ) | set(_nested_strings(prior_ledger.get("protected_packed_sha256", ())))
    team_hashes = {normalize_sha256(value) for value in prior_teams}
    pairing_ids = {
        str(value)
        for value in prior_ledger.get("protected_pairing_ids", ())
        if str(value)
    }
    manifest_hashes = {
        normalize_sha256(value)
        for value in _nested_strings(prior_ledger.get("protected_manifest_hashes", ()))
    }
    for source in prior_ledger.get("sources", ()):
        if isinstance(source, Mapping) and source.get("manifest_sha256"):
            manifest_hashes.add(normalize_sha256(source["manifest_sha256"]))

    split_summary: dict[str, Any] = {}
    for split in ("dev", "holdout"):
        manifest = evaluation_manifests[split]
        if manifest.get("version") != 3 or manifest.get("split") != split:
            raise SplitFreezeError(f"authoring ledger requires immutable v3 {split}")
        if manifest.get("immutable") is not True:
            raise SplitFreezeError(f"authoring ledger {split} manifest is mutable")
        players = (manifest.get("player") or {}).get("teams") or []
        opponents = (manifest.get("opponent") or {}).get("teams") or []
        if not players or len(players) != len(opponents):
            raise SplitFreezeError(f"authoring ledger {split} pairings are incomplete")
        split_pairs = []
        for player, opponent in zip(players, opponents):
            player_hash = normalize_sha256(player.get("packed_sha256"))
            opponent_hash = normalize_sha256(opponent.get("packed_sha256"))
            team_hashes.update((player_hash, opponent_hash))
            pairing = _pairing_id(player_hash, opponent_hash)
            pairing_ids.add(pairing)
            split_pairs.append(pairing)
        manifest_hash = sha256_bytes(canonical_json_bytes(manifest))
        manifest_hashes.add(manifest_hash)
        split_summary[split] = {
            "manifest_sha256": manifest_hash,
            "pairing_ids": split_pairs,
            "player_team_fingerprints": [
                normalize_sha256(team.get("packed_sha256")) for team in players
            ],
            "opponent_team_fingerprints": [
                normalize_sha256(team.get("packed_sha256")) for team in opponents
            ],
        }

    return {
        "schema": "pokechamp-authoring-protected-split-ledger-v1",
        "immutable": True,
        "source_protected_ledger_sha256": normalize_sha256(prior_ledger_sha256),
        "protected_pairing_ids": sorted(pairing_ids),
        "protected_team_fingerprints": sorted(team_hashes),
        "protected_manifest_hashes": sorted(manifest_hashes),
        "evaluation_splits": split_summary,
    }


def build_v3_manifest(
    *,
    split: str,
    allocation: Mapping[str, Sequence[TeamRecord]],
    battle_format: str,
    set_name: str,
    dataset_revision: str,
    pool_size: int,
    pool_ledger_sha256: str,
    protected_ledger_sha256: str,
    seed: int = SPLIT_SEED,
) -> dict[str, Any]:
    if split not in SPLITS:
        raise SplitFreezeError(f"unknown split: {split}")
    if set(allocation) != set(ROLES):
        raise SplitFreezeError("allocation must contain player and opponent")
    lengths = {len(allocation[role]) for role in ROLES}
    if len(lengths) != 1 or not lengths:
        raise SplitFreezeError("player/opponent allocations must be co-length")
    manifest: dict[str, Any] = {
        "version": 3,
        "schema": "pokechamp-fixed-team-manifest-v3",
        "mode": "fixed",
        "immutable": True,
        "battle_format": battle_format,
        "split": split,
        "n_battles": lengths.pop(),
        "seed": seed,
        "dataset": {
            "set": set_name,
            "revision": dataset_revision,
            "pool_size": pool_size,
            "pool_ledger_sha256": normalize_sha256(pool_ledger_sha256),
        },
        "protected_ledger_sha256": normalize_sha256(protected_ledger_sha256),
        "description": (
            "AgenticSTS evolution split: five dynamic-score rank quintiles; "
            "globally disjoint raw and canonical packed team identities."
        ),
        "custom_purpose": "agenticsts-memory-evolution",
    }
    for role in ROLES:
        teams = list(allocation[role])
        manifest[role] = {
            "set": set_name,
            "indices": [record.pool_index for record in teams],
            "teams": [record.manifest_dict() for record in teams],
            "allocation": {
                "role": role,
                "split": split,
                "per_quintile": SPLIT_COUNTS[split],
                "quintiles": list(QUINTILES),
                "order": "role_then_train_dev_holdout;seeded_shuffle",
            },
        }
    return manifest


def write_immutable(path: Path, data: bytes) -> None:
    """Create a frozen artifact, accepting only a byte-identical rerun."""
    if path.exists():
        if path.read_bytes() != data:
            raise SplitFreezeError(f"immutable artifact already differs: {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def validate_showdown_team(
    packed_team: str,
    battle_format: str,
    showdown_dir: Path,
    *,
    timeout_seconds: float = 30.0,
) -> tuple[bool, str]:
    """Run the vendored Showdown validator against one canonical packed team."""
    showdown_dir = showdown_dir.resolve()
    executable = (showdown_dir / "pokemon-showdown").resolve()
    if not executable.is_file():
        raise SplitFreezeError(f"Showdown validator is missing: {executable}")
    try:
        completed = subprocess.run(
            ["node", str(executable), "validate-team", battle_format],
            input=packed_team,
            text=True,
            capture_output=True,
            timeout=timeout_seconds,
            check=False,
            cwd=str(showdown_dir),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SplitFreezeError(f"Showdown validation failed to run: {exc}") from exc
    detail = (completed.stderr or completed.stdout or "").strip()
    return completed.returncode == 0, detail


def validate_selected_teams(
    allocation: Mapping[str, Mapping[str, Sequence[TeamRecord]]],
    *,
    battle_format: str,
    showdown_dir: Path,
    validator: Callable[[str, str, Path], tuple[bool, str]] = validate_showdown_team,
    fail_on_invalid: bool = True,
) -> dict[str, dict[str, Any]]:
    """Validate every selected content identity exactly once.

    ``fail_on_invalid=False`` is used only by the freezer's deterministic
    rejection-sampling loop.  The default remains fail-closed for callers that
    are validating an already-frozen allocation.
    """
    unique = {
        record.packed_sha256: record
        for split in SPLITS
        for role in ROLES
        for record in allocation[split][role]
    }
    results: dict[str, dict[str, Any]] = {}
    first_rejection: tuple[TeamRecord, str] | None = None
    for digest, record in sorted(unique.items()):
        valid, detail = validator(record.packed_team, battle_format, showdown_dir)
        results[digest] = {"valid": bool(valid), "detail": detail}
        if not valid and first_rejection is None:
            first_rejection = (record, detail)
    if fail_on_invalid and first_rejection is not None:
        record, detail = first_rejection
        raise SplitFreezeError(
            f"Showdown rejected selected team {record.path}: {detail}"
        )
    return results


def allocate_showdown_legal_splits(
    records: Sequence[TeamRecord],
    *,
    protected_packed_sha256: Iterable[str] = (),
    seed: int = SPLIT_SEED,
    battle_format: str,
    showdown_dir: Path,
    validator: Callable[[str, str, Path], tuple[bool, str]] = validate_showdown_team,
) -> tuple[
    dict[str, dict[str, list[TeamRecord]]],
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    int,
]:
    """Allocate with a fixed seed while deterministically rejecting illegal teams.

    The source pool and its rank quintiles remain unchanged.  If a selected
    candidate is rejected by the pinned Showdown validator, its packed hash is
    added to an explicit exclusion set and the allocation is replayed with the
    same seed.  Validation results are cached by content hash, so a candidate is
    never billed to the validator twice across iterations.
    """

    protected = {normalize_sha256(value) for value in protected_packed_sha256}
    rejected: dict[str, dict[str, Any]] = {}
    validation_cache: dict[str, tuple[bool, str]] = {}

    def cached_validator(
        packed_team: str,
        selected_format: str,
        selected_showdown_dir: Path,
    ) -> tuple[bool, str]:
        digest = sha256_bytes(packed_team.encode("utf-8"))
        if digest not in validation_cache:
            validation_cache[digest] = validator(
                packed_team,
                selected_format,
                selected_showdown_dir,
            )
        return validation_cache[digest]

    for iteration in range(1, len(records) + 2):
        allocation = allocate_stratified_splits(
            records,
            protected_packed_sha256=protected | set(rejected),
            seed=seed,
        )
        validation = validate_selected_teams(
            allocation,
            battle_format=battle_format,
            showdown_dir=showdown_dir,
            validator=cached_validator,
            fail_on_invalid=False,
        )
        invalid = {
            digest: dict(result)
            for digest, result in validation.items()
            if result.get("valid") is not True
        }
        if not invalid:
            return allocation, validation, rejected, iteration
        new_invalid = set(invalid) - set(rejected)
        if not new_invalid:
            raise SplitFreezeError(
                "Showdown legality rejection sampling made no progress"
            )
        rejected.update({digest: invalid[digest] for digest in sorted(new_invalid)})

    raise SplitFreezeError("Showdown legality rejection sampling did not converge")


__all__ = [
    "DYNAMIC_V2_MANIFEST_NAME",
    "DYNAMIC_V2_MANIFEST_SHA256",
    "DYNAMIC_V2_TEAM_COUNT",
    "QUINTILES",
    "ROLES",
    "SPLITS",
    "SPLIT_COUNTS",
    "SPLIT_SEED",
    "SplitFreezeError",
    "TeamRecord",
    "allocate_stratified_splits",
    "allocate_showdown_legal_splits",
    "assign_rank_quintiles",
    "build_authoring_protected_ledger",
    "build_protected_ledger",
    "build_v3_manifest",
    "canonical_json_bytes",
    "normalize_sha256",
    "pool_ledger_bytes",
    "scan_team_pool",
    "sha256_bytes",
    "showdown_runtime_files",
    "showdown_runtime_sha256",
    "validate_selected_teams",
    "validate_showdown_team",
    "write_immutable",
]
