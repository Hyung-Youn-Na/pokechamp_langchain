"""Durable, canonical artifact helpers for offline memory evolution.

Unlike gameplay telemetry, evolution commits are fail-closed.  Every durable
write is flushed, fsynced, and installed with an atomic rename on the same
filesystem.  This module is intentionally independent from the live memory
models so a failed schema migration cannot mutate an already-published store.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping


def canonical_json_bytes(value: Any, *, newline: bool = False) -> bytes:
    """Return deterministic UTF-8 JSON bytes."""

    raw = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return raw + (b"\n" if newline else b"")


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fsync_directory(path: Path) -> None:
    """Persist directory-entry changes (POSIX)."""

    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_bytes(path: Path, raw: bytes, *, exclusive: bool = False) -> None:
    """Durably install *raw* at *path*.

    ``exclusive`` refuses to replace an existing artifact.  It is used for
    immutable assignment/result records; mutable refs use the default atomic
    replacement behavior.
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    if exclusive and path.exists():
        raise FileExistsError(path)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if exclusive:
            # Hard-link installation is atomic and refuses an existing name;
            # unlike a check-then-replace sequence it has no overwrite race.
            tmp.chmod(0o444)
            readonly_fd = os.open(tmp, os.O_RDONLY)
            try:
                os.fsync(readonly_fd)
            finally:
                os.close(readonly_fd)
            os.link(tmp, path)
            tmp.unlink()
        else:
            os.replace(tmp, path)
        fsync_directory(path.parent)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def atomic_write_json(path: Path, value: Any, *, exclusive: bool = False) -> None:
    atomic_write_bytes(
        path, canonical_json_bytes(value, newline=True), exclusive=exclusive
    )


def read_json(path: Path) -> Any:
    with path.open("rb") as stream:
        return json.load(stream)


def stable_record_id(record: Mapping[str, Any]) -> str:
    """Stable ordering key shared by snapshot JSONL/list serializers."""

    for key in ("episode_id", "guide_id", "skill_id", "assignment_id", "id"):
        value = record.get(key)
        if value not in (None, ""):
            return str(value)
    return sha256_bytes(canonical_json_bytes(record))


def canonical_jsonl(records: Iterable[Mapping[str, Any]]) -> bytes:
    ordered = sorted((dict(item) for item in records), key=stable_record_id)
    if not ordered:
        return b""
    return b"".join(canonical_json_bytes(item, newline=True) for item in ordered)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("rb") as stream:
        for line_number, raw in enumerate(stream, start=1):
            if not raw.strip():
                continue
            try:
                value = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"invalid JSONL at {path}:{line_number}: {exc}"
                ) from exc
            if not isinstance(value, dict):
                raise ValueError(f"JSONL row is not an object at {path}:{line_number}")
            rows.append(value)
    return rows


def artifact_descriptor(raw: bytes, *, records: int | None = None) -> dict[str, Any]:
    descriptor: dict[str, Any] = {"sha256": sha256_bytes(raw), "bytes": len(raw)}
    if records is not None:
        descriptor["records"] = int(records)
    return descriptor


__all__ = [
    "artifact_descriptor",
    "atomic_write_bytes",
    "atomic_write_json",
    "canonical_json_bytes",
    "canonical_jsonl",
    "fsync_directory",
    "read_json",
    "read_jsonl",
    "sha256_bytes",
    "sha256_file",
    "stable_record_id",
]
