"""Fail-closed content-addressed memory snapshots."""

from __future__ import annotations

import os
import re
import shutil
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .artifacts import (
    artifact_descriptor,
    canonical_json_bytes,
    canonical_jsonl,
    fsync_directory,
    read_json,
    read_jsonl,
    sha256_bytes,
    stable_record_id,
)
from .journal import DurableFileLock


SNAPSHOT_SCHEMA = "pokechamp-memory-snapshot-v1"
CORE_FILES = ("episodes.jsonl", "guides.json", "skills.json", "audit.json")
LAYER_FILES = {
    "episodes": "episodes.jsonl",
    "guides": "guides.json",
    "skills": "skills.json",
}
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


class SnapshotError(RuntimeError):
    pass


class SnapshotIntegrityError(SnapshotError):
    pass


class SnapshotDiffError(SnapshotError):
    pass


@dataclass(frozen=True, slots=True)
class Snapshot:
    snapshot_hash: str
    path: Path
    manifest: Mapping[str, Any]
    episodes: tuple[dict[str, Any], ...]
    guides: Mapping[str, Any]
    skills: tuple[dict[str, Any], ...]
    audit: Mapping[str, Any]

    @property
    def store_dir(self) -> Path:
        """Directory accepted by the live read-only store factory."""

        return self.path

    @property
    def parent_hash(self) -> str | None:
        value = self.manifest.get("parent_hash")
        return str(value) if value else None

    @property
    def experience_index(self) -> int:
        return int(self.manifest.get("experience_index", 0))


def _unique_records(
    records: Iterable[Mapping[str, Any]], label: str
) -> list[dict[str, Any]]:
    result = [dict(record) for record in records]
    identifiers = [stable_record_id(record) for record in result]
    if len(set(identifiers)) != len(identifiers):
        raise SnapshotIntegrityError(f"duplicate {label} identifiers")
    return sorted(result, key=stable_record_id)


def _write_fsynced(path: Path, raw: bytes) -> None:
    with path.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


def _assert_audit_safe(audit: Mapping[str, Any]) -> None:
    forbidden: list[str] = []

    def walk(value: Any, path: str = "") -> None:
        if isinstance(value, Mapping):
            for key, child in value.items():
                name = str(key)
                child_path = f"{path}.{name}" if path else name
                if name in {
                    "raw_response",
                    "system_prompt",
                    "user_prompt",
                    "full_prompt",
                    "absolute_path",
                }:
                    forbidden.append(child_path)
                walk(child, child_path)
        elif isinstance(value, (list, tuple)):
            for index, child in enumerate(value):
                walk(child, f"{path}[{index}]")

    walk(audit)
    if forbidden:
        raise SnapshotIntegrityError(
            f"unsafe raw material in snapshot audit: {sorted(forbidden)}"
        )


class SnapshotRepository:
    """Immutable object store rooted at ``objects/sha256/<hash>``."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.objects = self.root / "objects" / "sha256"
        self.staging = self.root / "staging"
        self.lock_path = self.root / "snapshot-repository.lock"

    def object_path(self, snapshot_hash: str) -> Path:
        digest = snapshot_hash.removeprefix("sha256:")
        if not _HASH_RE.fullmatch(digest):
            raise SnapshotIntegrityError(f"invalid snapshot hash: {snapshot_hash!r}")
        return self.objects / digest

    @staticmethod
    def _identity_manifest(manifest: Mapping[str, Any]) -> dict[str, Any]:
        identity = dict(manifest)
        identity.pop("snapshot_hash", None)
        return identity

    @classmethod
    def _manifest_hash(cls, manifest: Mapping[str, Any]) -> str:
        return sha256_bytes(canonical_json_bytes(cls._identity_manifest(manifest)))

    def open(self, snapshot_hash: str) -> Snapshot:
        """Open and fully verify a published snapshot, or raise."""

        digest = snapshot_hash.removeprefix("sha256:")
        path = self.object_path(digest)
        if not path.is_dir() or path.is_symlink():
            raise SnapshotIntegrityError(f"snapshot object is missing: {digest}")
        if stat.S_IMODE(path.stat().st_mode) & 0o222:
            raise SnapshotIntegrityError(
                f"snapshot object directory is writable: {digest}"
            )
        manifest_path = path / "snapshot.json"
        if not manifest_path.is_file() or manifest_path.is_symlink():
            raise SnapshotIntegrityError(f"snapshot manifest is missing: {digest}")
        manifest = read_json(manifest_path)
        if not isinstance(manifest, dict) or manifest.get("schema") != SNAPSHOT_SCHEMA:
            raise SnapshotIntegrityError(f"invalid snapshot manifest: {digest}")
        if manifest.get("snapshot_hash") != digest:
            raise SnapshotIntegrityError(f"snapshot hash/path mismatch: {digest}")
        if self._manifest_hash(manifest) != digest:
            raise SnapshotIntegrityError(f"snapshot manifest hash mismatch: {digest}")
        files = manifest.get("files")
        if not isinstance(files, dict) or set(files) != set(CORE_FILES):
            raise SnapshotIntegrityError(f"unexpected snapshot file set: {digest}")
        actual_names = {item.name for item in path.iterdir()}
        if actual_names != set(CORE_FILES) | {"snapshot.json"}:
            raise SnapshotIntegrityError(f"unmanifested files in snapshot: {digest}")
        for name in CORE_FILES:
            file_path = path / name
            if not file_path.is_file() or file_path.is_symlink():
                raise SnapshotIntegrityError(
                    f"invalid snapshot member {name}: {digest}"
                )
            if stat.S_IMODE(file_path.stat().st_mode) & 0o222:
                raise SnapshotIntegrityError(
                    f"snapshot member is writable {name}: {digest}"
                )
            raw = file_path.read_bytes()
            descriptor = files[name]
            if not isinstance(descriptor, dict):
                raise SnapshotIntegrityError(f"invalid descriptor for {name}: {digest}")
            if descriptor.get("sha256") != sha256_bytes(raw):
                raise SnapshotIntegrityError(f"digest mismatch for {name}: {digest}")
            if descriptor.get("bytes") != len(raw):
                raise SnapshotIntegrityError(f"size mismatch for {name}: {digest}")
        episodes = _unique_records(read_jsonl(path / "episodes.jsonl"), "episode")
        guides = read_json(path / "guides.json")
        skills = read_json(path / "skills.json")
        audit = read_json(path / "audit.json")
        if not isinstance(guides, dict):
            raise SnapshotIntegrityError(f"guides.json is not an object: {digest}")
        if not isinstance(skills, list):
            raise SnapshotIntegrityError(f"skills.json is not a list: {digest}")
        if not isinstance(audit, dict):
            raise SnapshotIntegrityError(f"audit.json is not an object: {digest}")
        skill_records = _unique_records(skills, "skill")
        expected_records = {
            "episodes.jsonl": len(episodes),
            "guides.json": len(guides),
            "skills.json": len(skill_records),
        }
        for name, count in expected_records.items():
            if files[name].get("records") != count:
                raise SnapshotIntegrityError(
                    f"record count mismatch for {name}: {digest}"
                )
        return Snapshot(
            snapshot_hash=digest,
            path=path,
            manifest=manifest,
            episodes=tuple(episodes),
            guides=dict(guides),
            skills=tuple(skill_records),
            audit=dict(audit),
        )

    @staticmethod
    def _validate_parent_child(
        parent: Snapshot,
        episodes: Sequence[Mapping[str, Any]],
        guides: Mapping[str, Any],
        skills: Sequence[Mapping[str, Any]],
        *,
        allowed_changes: frozenset[str],
        require_one_episode: bool,
    ) -> frozenset[str]:
        unknown = allowed_changes - frozenset(LAYER_FILES)
        if unknown:
            raise SnapshotDiffError(
                f"unknown diff allowlist entries: {sorted(unknown)}"
            )
        new_episodes = _unique_records(episodes, "episode")
        new_skills = _unique_records(skills, "skill")
        changed: set[str] = set()
        if list(parent.episodes) != new_episodes:
            changed.add("episodes")
        if dict(parent.guides) != dict(guides):
            changed.add("guides")
        if list(parent.skills) != new_skills:
            changed.add("skills")
        forbidden = changed - allowed_changes
        if forbidden:
            raise SnapshotDiffError(
                f"parent-child diff outside allowlist: {sorted(forbidden)}"
            )
        parent_by_id = {stable_record_id(item): item for item in parent.episodes}
        child_by_id = {stable_record_id(item): item for item in new_episodes}
        removed = set(parent_by_id) - set(child_by_id)
        modified = {
            key
            for key in set(parent_by_id) & set(child_by_id)
            if parent_by_id[key] != child_by_id[key]
        }
        if removed or modified:
            raise SnapshotDiffError(
                f"episodes are append-only (removed={sorted(removed)}, modified={sorted(modified)})"
            )
        added = set(child_by_id) - set(parent_by_id)
        if require_one_episode and len(added) != 1:
            raise SnapshotDiffError(
                f"battle child must add exactly one episode, got {len(added)}"
            )
        return frozenset(changed)

    def publish(
        self,
        *,
        parent_hash: str | None,
        experience_index: int,
        lineage_id: str,
        assignment_id: str,
        episodes: Sequence[Mapping[str, Any]],
        guides: Mapping[str, Any],
        skills: Sequence[Mapping[str, Any]],
        audit: Mapping[str, Any],
        allowed_changes: frozenset[str] = frozenset({"episodes", "guides", "skills"}),
        require_one_episode: bool = True,
        relationship: str = "lineage_child",
        metadata: Mapping[str, Any] | None = None,
    ) -> Snapshot:
        """Publish a complete child without ever modifying the parent."""

        if experience_index < 0:
            raise ValueError("experience_index must be non-negative")
        self.objects.mkdir(parents=True, exist_ok=True)
        self.staging.mkdir(parents=True, exist_ok=True)
        with DurableFileLock(self.lock_path):
            parent: Snapshot | None = None
            parent_manifest_hash = ""
            if parent_hash:
                parent = self.open(parent_hash)
                parent_manifest_hash = self._manifest_hash(parent.manifest)
                if (
                    relationship == "lineage_child"
                    and experience_index != parent.experience_index + 1
                ):
                    raise SnapshotDiffError(
                        "lineage child experience index must equal parent + 1"
                    )
                changed = self._validate_parent_child(
                    parent,
                    episodes,
                    guides,
                    skills,
                    allowed_changes=allowed_changes,
                    require_one_episode=require_one_episode,
                )
            else:
                if relationship != "root" or experience_index != 0:
                    raise SnapshotDiffError(
                        "a parentless snapshot must be root experience 0"
                    )
                changed = frozenset({"episodes", "guides", "skills"})

            episode_records = _unique_records(episodes, "episode")
            skill_records = _unique_records(skills, "skill")
            guide_records = dict(guides)
            audit_record = dict(audit)
            _assert_audit_safe(audit_record)
            payloads = {
                "episodes.jsonl": canonical_jsonl(episode_records),
                "guides.json": canonical_json_bytes(guide_records, newline=True),
                "skills.json": canonical_json_bytes(skill_records, newline=True),
                "audit.json": canonical_json_bytes(audit_record, newline=True),
            }
            files = {
                name: artifact_descriptor(
                    raw,
                    records=(
                        len(episode_records)
                        if name == "episodes.jsonl"
                        else (
                            len(guide_records)
                            if name == "guides.json"
                            else len(skill_records) if name == "skills.json" else None
                        )
                    ),
                )
                for name, raw in payloads.items()
            }
            manifest: dict[str, Any] = {
                "schema": SNAPSHOT_SCHEMA,
                "parent_hash": parent.snapshot_hash if parent else None,
                "experience_index": experience_index,
                "lineage_id": lineage_id,
                "assignment_id": assignment_id,
                "relationship": relationship,
                "changed_layers": sorted(changed),
                "files": files,
                "metadata": dict(metadata or {}),
            }
            digest = self._manifest_hash(manifest)
            manifest["snapshot_hash"] = digest
            target = self.object_path(digest)
            if target.exists():
                existing = self.open(digest)
                if dict(existing.manifest) != manifest:
                    raise SnapshotIntegrityError(
                        f"hash collision/non-identical object: {digest}"
                    )
                return existing

            stage = self.staging / f"{digest}.{uuid.uuid4().hex}"
            stage.mkdir(mode=0o700)
            try:
                for name, raw in payloads.items():
                    _write_fsynced(stage / name, raw)
                _write_fsynced(
                    stage / "snapshot.json",
                    canonical_json_bytes(manifest, newline=True),
                )
                for member in stage.iterdir():
                    member.chmod(0o444)
                stage.chmod(0o555)
                fsync_directory(stage)
                os.rename(stage, target)
                fsync_directory(self.objects)
            finally:
                if stage.exists():
                    shutil.rmtree(stage)
            published = self.open(digest)
            if parent is not None:
                parent_after = self.open(parent.snapshot_hash)
                if self._manifest_hash(parent_after.manifest) != parent_manifest_hash:
                    raise SnapshotIntegrityError(
                        "parent snapshot mutated during publish"
                    )
            return published

    def import_store(
        self,
        store_dir: Path | str,
        *,
        lineage_id: str = "P0",
        assignment_id: str = "P0",
        audit: Mapping[str, Any] | None = None,
    ) -> Snapshot:
        """Canonicalize an audited legacy store into immutable P0."""

        source = Path(store_dir)
        episodes_path = source / "episodes.jsonl"
        guides_path = source / "guides.json"
        skills_path = source / "skills.json"
        audit_path = source / "audit.json"
        episodes = read_jsonl(episodes_path) if episodes_path.exists() else []
        guides = read_json(guides_path) if guides_path.exists() else {}
        skills = read_json(skills_path) if skills_path.exists() else []
        source_audit = read_json(audit_path) if audit_path.exists() else None
        if (
            not isinstance(guides, dict)
            or not isinstance(skills, list)
            or (source_audit is not None and not isinstance(source_audit, dict))
        ):
            raise SnapshotIntegrityError("legacy store has invalid guide/skill shape")
        effective_audit = (
            dict(audit)
            if audit is not None
            else (
                dict(source_audit)
                if source_audit is not None
                else {"schema": "pokechamp-import-audit-v1"}
            )
        )
        return self.publish(
            parent_hash=None,
            experience_index=0,
            lineage_id=lineage_id,
            assignment_id=assignment_id,
            episodes=episodes,
            guides=guides,
            skills=skills,
            audit=effective_audit,
            require_one_episode=False,
            relationship="root",
        )

    def is_ancestor(self, ancestor_hash: str, descendant_hash: str) -> bool:
        ancestor = ancestor_hash.removeprefix("sha256:")
        current = self.open(descendant_hash)
        seen: set[str] = set()
        while True:
            if current.snapshot_hash == ancestor:
                return True
            if current.snapshot_hash in seen or current.parent_hash is None:
                return False
            seen.add(current.snapshot_hash)
            current = self.open(current.parent_hash)

    def derive_arm_snapshot(
        self,
        parent_p0: str,
        evolved_s30: str,
        arm: str,
    ) -> Snapshot:
        """Return/materialize M1..M4 without mutating either source snapshot."""

        if arm not in {"M1", "M2", "M3", "M4"}:
            raise ValueError("arm must be M1, M2, M3, or M4")
        parent = self.open(parent_p0)
        evolved = self.open(evolved_s30)
        if not self.is_ancestor(parent.snapshot_hash, evolved.snapshot_hash):
            raise SnapshotDiffError("P0 is not an ancestor of the evolved snapshot")
        if arm == "M1":
            return parent
        if arm == "M4":
            return evolved
        if arm == "M2":
            episodes, guides, skills = evolved.episodes, evolved.guides, parent.skills
            allowlist = frozenset({"episodes", "guides"})
        else:
            episodes, guides, skills = parent.episodes, parent.guides, evolved.skills
            allowlist = frozenset({"skills"})
        return self.publish(
            parent_hash=parent.snapshot_hash,
            experience_index=evolved.experience_index,
            lineage_id=str(evolved.manifest.get("lineage_id", "")),
            assignment_id=f"derive-{arm}-{evolved.snapshot_hash[:12]}",
            episodes=episodes,
            guides=guides,
            skills=skills,
            audit={
                "derivation": {
                    "arm": arm,
                    "parent_p0": parent.snapshot_hash,
                    "evolved_s30": evolved.snapshot_hash,
                }
            },
            allowed_changes=allowlist,
            require_one_episode=False,
            relationship="derived_arm",
            metadata={"arm": arm, "source_evolved_hash": evolved.snapshot_hash},
        )


def derive_arm_snapshot(
    repository: SnapshotRepository,
    parent_p0: str,
    evolved_s30: str,
    arm: str,
) -> Snapshot:
    return repository.derive_arm_snapshot(parent_p0, evolved_s30, arm)


__all__ = [
    "CORE_FILES",
    "SNAPSHOT_SCHEMA",
    "Snapshot",
    "SnapshotDiffError",
    "SnapshotError",
    "SnapshotIntegrityError",
    "SnapshotRepository",
    "derive_arm_snapshot",
]
