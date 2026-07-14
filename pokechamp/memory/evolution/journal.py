"""Hash-chained, fsynced event journal for lineage recovery."""

from __future__ import annotations

import fcntl
import json
import os
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Iterator, Mapping

from .artifacts import canonical_json_bytes, fsync_directory, sha256_bytes


class JournalCorruptionError(RuntimeError):
    pass


class IdempotencyConflictError(RuntimeError):
    pass


class DurableFileLock(AbstractContextManager["DurableFileLock"]):
    """A fail-closed POSIX advisory lock.

    The live store lock intentionally degrades to a no-op.  Evolution commits
    must never do that: failure to acquire/open this lock is a hard error.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def __enter__(self) -> "DurableFileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(self._fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc: object) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None


class EventJournal:
    """Append-only journal with integrity and idempotency checks."""

    SCHEMA = "pokechamp-evolution-journal-v1"

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")

    @staticmethod
    def _event_hash(event_without_hash: Mapping[str, Any]) -> str:
        return sha256_bytes(canonical_json_bytes(event_without_hash))

    def _read_unlocked(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        events: list[dict[str, Any]] = []
        previous = ""
        seen_keys: dict[str, dict[str, Any]] = {}
        with self.path.open("rb") as stream:
            for line_number, raw in enumerate(stream, start=1):
                if not raw.strip():
                    continue
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise JournalCorruptionError(
                        f"invalid journal JSON at {self.path}:{line_number}: {exc}"
                    ) from exc
                if not isinstance(event, dict):
                    raise JournalCorruptionError(
                        f"journal row is not an object at {self.path}:{line_number}"
                    )
                expected_sequence = len(events) + 1
                if event.get("schema") != self.SCHEMA:
                    raise JournalCorruptionError(
                        f"bad journal schema at line {line_number}"
                    )
                if event.get("sequence") != expected_sequence:
                    raise JournalCorruptionError(
                        f"journal sequence mismatch at line {line_number}"
                    )
                if event.get("previous_event_hash", "") != previous:
                    raise JournalCorruptionError(
                        f"journal hash chain mismatch at line {line_number}"
                    )
                claimed = str(event.get("event_hash", ""))
                payload = dict(event)
                payload.pop("event_hash", None)
                if claimed != self._event_hash(payload):
                    raise JournalCorruptionError(
                        f"journal event hash mismatch at line {line_number}"
                    )
                key = str(event.get("idempotency_key", ""))
                if not key:
                    raise JournalCorruptionError(
                        f"missing idempotency key at line {line_number}"
                    )
                if key in seen_keys and seen_keys[key] != event:
                    raise JournalCorruptionError(f"conflicting idempotency key {key!r}")
                seen_keys[key] = event
                previous = claimed
                events.append(event)
        return events

    def read(self) -> list[dict[str, Any]]:
        with DurableFileLock(self.lock_path):
            return self._read_unlocked()

    def append(
        self,
        event_type: str,
        *,
        assignment_id: str,
        idempotency_key: str,
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append once, or return the byte-equivalent prior event."""

        if not event_type or not assignment_id or not idempotency_key:
            raise ValueError(
                "event_type, assignment_id, and idempotency_key are required"
            )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with DurableFileLock(self.lock_path):
            events = self._read_unlocked()
            requested_payload = dict(payload or {})
            for existing in events:
                if existing["idempotency_key"] != idempotency_key:
                    continue
                if (
                    existing["event_type"] != event_type
                    or existing["assignment_id"] != assignment_id
                    or existing.get("payload", {}) != requested_payload
                ):
                    raise IdempotencyConflictError(idempotency_key)
                return existing
            event: dict[str, Any] = {
                "schema": self.SCHEMA,
                "sequence": len(events) + 1,
                "event_type": event_type,
                "assignment_id": assignment_id,
                "idempotency_key": idempotency_key,
                "previous_event_hash": events[-1]["event_hash"] if events else "",
                "payload": requested_payload,
            }
            event["event_hash"] = self._event_hash(event)
            existed = self.path.exists()
            with self.path.open("ab") as stream:
                stream.write(canonical_json_bytes(event, newline=True))
                stream.flush()
                os.fsync(stream.fileno())
            if not existed:
                fsync_directory(self.path.parent)
            return event

    def for_assignment(self, assignment_id: str) -> list[dict[str, Any]]:
        return [e for e in self.read() if e["assignment_id"] == assignment_id]

    def iter_type(self, event_type: str) -> Iterator[dict[str, Any]]:
        for event in self.read():
            if event["event_type"] == event_type:
                yield event


__all__ = [
    "DurableFileLock",
    "EventJournal",
    "IdempotencyConflictError",
    "JournalCorruptionError",
]
