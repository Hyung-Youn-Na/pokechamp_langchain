"""JSONL/JSON stores with atomic writes, file locking, and read-only guards.

Gameplay opens episode/guide/skill stores **read-only**. The only live-process
writes are append-only decision/terminal telemetry (``TelemetryStore``),
which is fail-open: a missing or unwritable telemetry directory never breaks
a battle. Post-battle evolution publishes complete immutable snapshots via
the separate evolution repository; it never calls these live mutators.

Every read path is fail-open: a missing or corrupt file yields an empty
result, never an exception that escapes the service. Mutators on a
read-only store raise ``ReadOnlyError``. The guard makes the gameplay/evolution
transaction boundary explicit.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
from typing import Any, Dict, List, Optional, Tuple

import orjson

from .config import (
    GUIDE_CONFIDENCE_THRESHOLD,
    L4_MAX_ITEMS,
    L5_MAX_ITEMS,
    SKILL_EXPLORATION_BONUS,
)
from .models import (
    BattleEpisode,
    DecisionTelemetry,
    MatchupGuide,
    Skill,
)


class ReadOnlyError(RuntimeError):
    """Raised when a mutator is called on a read-only store."""


class StoreSchemaError(ValueError):
    """A live store contains a record outside its schema/format envelope."""


class StoreHashMismatchError(ValueError):
    """The selected store does not match the requested content hash."""


class StoreMutationError(RuntimeError):
    """A read-only store's content changed after it was opened."""


class _FileLock:
    """POSIX ``fcntl.flock`` exclusive lock on a sidecar ``.lock`` file.

    Falls back to a no-op on platforms without ``fcntl`` or when the lock
    file is unwritable (e.g. an immutable snapshot directory) — frozen reads
    are lock-free anyway, and telemetry writes are append-only JSONL where
    a missing lock degrades to last-writer-wins, not corruption.
    """

    def __init__(self, path: str) -> None:
        self._path = path
        self._fd: Optional[int] = None

    def __enter__(self) -> "_FileLock":
        try:
            self._fd = os.open(self._path, os.O_CREAT | os.O_RDWR, 0o644)
            fcntl.flock(self._fd, fcntl.LOCK_EX)
        except (OSError, AttributeError):
            if self._fd is not None:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = None
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._fd is None:
            return
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        except (OSError, AttributeError):
            pass
        try:
            os.close(self._fd)
        except OSError:
            pass
        self._fd = None


def _read_bytes(path: str) -> Optional[bytes]:
    """Read file bytes, returning ``None`` if missing/unreadable (fail-open)."""
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except (FileNotFoundError, IsADirectoryError, PermissionError, OSError):
        return None


def _assert_raw_envelope(
    record: Any,
    expected_schema_version: Optional[int],
    expected_format: Optional[str],
) -> None:
    """Strict stores require an explicit provenance envelope on every row."""
    if not isinstance(record, dict):
        raise StoreSchemaError("record is not an object")
    provenance = record.get("provenance")
    if not isinstance(provenance, dict):
        raise StoreSchemaError("record has no explicit provenance envelope")
    if (
        expected_schema_version is not None
        and provenance.get("schema_version") != expected_schema_version
    ):
        raise StoreSchemaError(
            "raw schema_version mismatch: "
            f"{provenance.get('schema_version')} != {expected_schema_version}"
        )
    if expected_format is not None and provenance.get("format") != expected_format:
        raise StoreSchemaError(
            f"raw format mismatch: {provenance.get('format')!r} "
            f"!= {expected_format!r}"
        )


# --------------------------------------------------------------------------- #
# EpisodeStore — append-only JSONL of finished battles (L4)
# --------------------------------------------------------------------------- #
class EpisodeStore:
    """Append-only JSONL store of ``BattleEpisode`` records."""

    def __init__(
        self,
        path: str,
        read_only: bool = True,
        expected_schema_version: Optional[int] = None,
        expected_format: Optional[str] = None,
        strict: bool = False,
    ) -> None:
        self._path = path
        self._read_only = read_only
        # When set, ``all``/``query`` silently drop records whose provenance
        # schema_version does not match — a soft gate for the future promotion
        # path (reading a candidate store that may mix schemas). ``None``
        # (default) accepts everything, so the seed read path is unchanged.
        self._expected_schema_version = expected_schema_version
        self._expected_format = expected_format
        self._strict = strict

    def _passes_schema_gate(self, ep: BattleEpisode) -> bool:
        schema_ok = (
            self._expected_schema_version is None
            or ep.provenance.schema_version == self._expected_schema_version
        )
        format_ok = (
            self._expected_format is None
            or ep.provenance.format == self._expected_format
        )
        return schema_ok and format_ok

    def all(self) -> List[BattleEpisode]:
        """All parseable episodes; corrupt lines are skipped (fail-open)."""
        raw = _read_bytes(self._path)
        if not raw:
            return []
        out: List[BattleEpisode] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = orjson.loads(line)
                if self._strict:
                    _assert_raw_envelope(
                        d, self._expected_schema_version, self._expected_format
                    )
                ep = BattleEpisode.from_dict(d)
                if self._strict:
                    self._validate_v2_episode(ep)
            except (orjson.JSONDecodeError, KeyError, ValueError, TypeError) as exc:
                if self._strict:
                    raise StoreSchemaError(
                        f"invalid episode record in {self._path}: {exc}"
                    ) from exc
                continue  # skip corrupt line
            if not self._passes_schema_gate(ep):
                if self._strict:
                    raise StoreSchemaError(
                        "episode schema/format mismatch: "
                        f"{ep.provenance.schema_version}/"
                        f"{ep.provenance.format}"
                    )
                continue  # soft schema gate (future promotion path)
            out.append(ep)
        return out

    @staticmethod
    def _validate_v2_episode(ep: BattleEpisode) -> None:
        """Reject result-only or oracle-tainted records in a strict v2 store."""

        from .validation import (
            assert_episode_no_oracle_fields,
            assert_snapshot_no_oracle,
        )

        if not (1 <= len(ep.decision_segments) <= 3):
            raise StoreSchemaError("strict v2 episode requires 1..3 decision segments")
        assert_episode_no_oracle_fields(ep)
        for segment in ep.decision_segments:
            if not segment.segment_id:
                raise StoreSchemaError("episode decision segment has no id")
            if not segment.legal_action_ids:
                raise StoreSchemaError("episode decision segment has no legal actions")
            if (
                not segment.actual_action_id
                or segment.actual_action_id not in segment.legal_action_ids
            ):
                raise StoreSchemaError("episode actual action is absent or illegal")
            if not segment.public_snapshot or not segment.next_public_snapshot:
                raise StoreSchemaError("episode decision transition is incomplete")
            assert_snapshot_no_oracle(segment.public_snapshot)
            assert_snapshot_no_oracle(segment.next_public_snapshot)

    def query(
        self,
        battle_format: Optional[str] = None,
        matchup_key: Optional[str] = None,
        limit: Optional[int] = L4_MAX_ITEMS,
    ) -> List[BattleEpisode]:
        """Episodes filtered by exact ``battle_format`` (required for safety).

        If ``matchup_key`` is given, only exact-key matches are returned;
        finer subset/overlap scoring is the retriever's job. Newest-first.
        """
        eps = self.all()
        if battle_format is not None:
            eps = [e for e in eps if e.battle_format == battle_format]
        if matchup_key is not None:
            eps = [e for e in eps if e.matchup_key == matchup_key]
        eps.sort(key=lambda e: (-e.experience_index, e.episode_id))
        if limit is not None:
            eps = eps[:limit]
        return eps

    def validate(self) -> None:
        """Eagerly validate a strict live store."""
        self.all()

    def append(self, episode: BattleEpisode) -> None:
        if self._read_only:
            raise ReadOnlyError(f"episode store is read-only: {self._path}")
        os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
        with _FileLock(self._path + ".lock"):
            with open(self._path, "ab") as fh:
                fh.write(orjson.dumps(episode.to_dict()))
                fh.write(b"\n")


# --------------------------------------------------------------------------- #
# GuideStore — JSON dict keyed by matchup_key (L4 consolidated)
# --------------------------------------------------------------------------- #
class GuideStore:
    """JSON store of ``MatchupGuide`` records keyed by ``matchup_key``."""

    def __init__(
        self,
        path: str,
        read_only: bool = True,
        expected_schema_version: Optional[int] = None,
        expected_format: Optional[str] = None,
        strict: bool = False,
    ) -> None:
        self._path = path
        self._read_only = read_only
        self._expected_schema_version = expected_schema_version
        self._expected_format = expected_format
        self._strict = strict

    def _check(self, guide: MatchupGuide) -> bool:
        ok = (
            self._expected_schema_version is None
            or guide.provenance.schema_version == self._expected_schema_version
        ) and (
            self._expected_format is None
            or guide.provenance.format == self._expected_format
        )
        if not ok and self._strict:
            raise StoreSchemaError(
                "guide schema/format mismatch: "
                f"{guide.provenance.schema_version}/{guide.provenance.format}"
            )
        return ok

    def _load(self) -> Dict[str, Dict[str, Any]]:
        raw = _read_bytes(self._path)
        if not raw:
            return {}
        try:
            data = orjson.loads(raw)
        except (orjson.JSONDecodeError, ValueError) as exc:
            if self._strict:
                raise StoreSchemaError(
                    f"invalid guides JSON in {self._path}: {exc}"
                ) from exc
            return {}
        if not isinstance(data, dict):
            if self._strict:
                raise StoreSchemaError(f"guides store is not an object: {self._path}")
            return {}
        return data

    def all(self) -> List[MatchupGuide]:
        out: List[MatchupGuide] = []
        for key, val in self._load().items():
            if not isinstance(val, dict):
                continue
            try:
                if self._strict:
                    _assert_raw_envelope(
                        val, self._expected_schema_version, self._expected_format
                    )
                guide = MatchupGuide.from_dict(val)
                if not self._key_matches(str(key), guide):
                    if self._strict:
                        raise StoreSchemaError(
                            f"guide outer/record key mismatch: {key!r} != "
                            f"{guide.matchup_key!r}"
                        )
                    continue
                if self._check(guide):
                    out.append(guide)
            except (KeyError, ValueError, TypeError) as exc:
                if self._strict:
                    raise StoreSchemaError(
                        f"invalid guide record in {self._path}: {exc}"
                    ) from exc
                continue
        return out

    @staticmethod
    def _key_matches(key: str, guide: MatchupGuide) -> bool:
        return key == guide.matchup_key and guide.matchup_key.endswith(
            f"@{guide.battle_format}"
        )

    def get(self, matchup_key: str) -> Optional[MatchupGuide]:
        data = self._load()
        val = data.get(matchup_key)
        if not isinstance(val, dict):
            return None
        try:
            if self._strict:
                _assert_raw_envelope(
                    val, self._expected_schema_version, self._expected_format
                )
            guide = MatchupGuide.from_dict(val)
        except (KeyError, ValueError, TypeError) as exc:
            if self._strict:
                raise StoreSchemaError(
                    f"invalid guide record in {self._path}: {exc}"
                ) from exc
            return None
        if not self._check(guide):
            return None
        if not self._key_matches(matchup_key, guide):
            if self._strict:
                raise StoreSchemaError(
                    f"guide outer/record key mismatch: {matchup_key!r} != "
                    f"{guide.matchup_key!r}"
                )
            return None
        if guide.confidence < GUIDE_CONFIDENCE_THRESHOLD:
            return None
        return guide

    def validate(self) -> None:
        self.all()

    def save_atomic(self, guide: MatchupGuide) -> None:
        if self._read_only:
            raise ReadOnlyError(f"guide store is read-only: {self._path}")
        os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
        with _FileLock(self._path + ".lock"):
            data = self._load()
            data[guide.matchup_key] = guide.to_dict()
            tmp = self._path + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(
                    orjson.dumps(
                        data,
                        option=orjson.OPT_INDENT_2 | orjson.OPT_SORT_KEYS,
                    )
                )
            os.replace(tmp, self._path)


# --------------------------------------------------------------------------- #
# SkillStore — JSON list of triggered skills (L5)
# --------------------------------------------------------------------------- #
class SkillStore:
    """JSON store of ``Skill`` records (a list)."""

    def __init__(
        self,
        path: str,
        read_only: bool = True,
        expected_schema_version: Optional[int] = None,
        expected_format: Optional[str] = None,
        strict: bool = False,
    ) -> None:
        self._path = path
        self._read_only = read_only
        self._expected_schema_version = expected_schema_version
        self._expected_format = expected_format
        self._strict = strict

    def _check(self, skill: Skill) -> bool:
        ok = (
            self._expected_schema_version is None
            or skill.provenance.schema_version == self._expected_schema_version
        ) and (
            self._expected_format is None
            or skill.provenance.format == self._expected_format
        )
        if not ok and self._strict:
            raise StoreSchemaError(
                "skill schema/format mismatch: "
                f"{skill.provenance.schema_version}/{skill.provenance.format}"
            )
        return ok

    def _load(self) -> List[Dict[str, Any]]:
        raw = _read_bytes(self._path)
        if not raw:
            return []
        try:
            data = orjson.loads(raw)
        except (orjson.JSONDecodeError, ValueError) as exc:
            if self._strict:
                raise StoreSchemaError(
                    f"invalid skills JSON in {self._path}: {exc}"
                ) from exc
            return []
        if not isinstance(data, list):
            if self._strict:
                raise StoreSchemaError(f"skills store is not a list: {self._path}")
            return []
        return [d for d in data if isinstance(d, dict)]

    def all(self) -> List[Skill]:
        out: List[Skill] = []
        for d in self._load():
            try:
                if self._strict:
                    _assert_raw_envelope(
                        d, self._expected_schema_version, self._expected_format
                    )
                skill = Skill.from_dict(d)
                if self._check(skill):
                    out.append(skill)
            except (KeyError, ValueError, TypeError) as exc:
                if self._strict:
                    raise StoreSchemaError(
                        f"invalid skill record in {self._path}: {exc}"
                    ) from exc
                continue
        return out

    def validate(self) -> None:
        self.all()

    def query(
        self,
        snapshot,
        category: Optional[str] = None,
        limit: int = L5_MAX_ITEMS,
    ) -> List[Tuple[Skill, float]]:
        """Return ``(skill, score)`` for triggered, active skills.

        Deterministic tie-break ``(score, priority, skill_id)`` replaces
        jitter. Selection is score-first; if a matching probation/evolved
        skill exists, one slot is reserved at the head for the best such skill
        so seed records and token trimming cannot starve exploration.
        """
        matched: List[Tuple[Skill, float]] = []
        for skill in self.all():
            if not skill.injectable:
                continue
            if category is not None and skill.category not in (
                category,
                "general",
            ):
                continue
            ok, relevance = skill.trigger.matches(snapshot)
            if not ok:
                continue
            score = relevance * skill.effective_priority
            if skill.usage_count == 0:
                score += SKILL_EXPLORATION_BONUS
            matched.append((skill, score))
        # Deterministic ordering: score desc, priority desc, skill_id asc.
        matched.sort(key=lambda kv: (-kv[1], -kv[0].priority, kv[0].skill_id))
        if limit <= 0:
            return []
        evolved = [kv for kv in matched if kv[0].is_evolved]
        if not evolved:
            return matched[:limit]

        # Keep the exploration record at the head. Context fitting removes
        # bucket tails first, so this ordering makes the reserved slot survive
        # token-pressure trimming as well as the initial top-k selection.
        reserved = evolved[0]
        result = [reserved]
        result.extend(
            item for item in matched if item[0].skill_id != reserved[0].skill_id
        )
        return result[:limit]

    def save_atomic(self, skills: List[Skill]) -> None:
        if self._read_only:
            raise ReadOnlyError(f"skill store is read-only: {self._path}")
        os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
        with _FileLock(self._path + ".lock"):
            tmp = self._path + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(
                    orjson.dumps(
                        [s.to_dict() for s in sorted(skills, key=lambda x: x.skill_id)],
                        option=orjson.OPT_INDENT_2 | orjson.OPT_SORT_KEYS,
                    )
                )
            os.replace(tmp, self._path)


# --------------------------------------------------------------------------- #
# TelemetryStore — read-write JSONL of per-decision records (fail-open)
# --------------------------------------------------------------------------- #
def _fsync_directory(path: str) -> None:
    """Best-effort directory fsync after creating a durable log/file."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(path or ".", flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _durable_append(path: str, payload: bytes) -> None:
    parent = os.path.dirname(path) or "."
    parent_existed = os.path.isdir(parent)
    file_existed = os.path.exists(path)
    os.makedirs(parent, exist_ok=True)
    with _FileLock(path + ".lock"):
        with open(path, "ab") as fh:
            fh.write(payload)
            fh.write(b"\n")
            fh.flush()
            os.fsync(fh.fileno())
    if not parent_existed or not file_existed:
        _fsync_directory(parent)


class TelemetryStore:
    """Append-only JSONL of ``DecisionTelemetry``. Null when path is None."""

    def __init__(self, path: Optional[str]) -> None:
        self._path = path

    @property
    def is_null(self) -> bool:
        return self._path is None

    def append(self, record: DecisionTelemetry) -> bool:
        if self._path is None:
            return True
        try:
            _durable_append(self._path, orjson.dumps(record.to_dict()))
            return True
        except OSError:
            # Fail-open: telemetry is best-effort; never break a battle.
            return False

    def append_terminal(self, record: Dict[str, Any]) -> bool:
        """Append a sanitized terminal event beside ``decisions.jsonl``."""
        if self._path is None:
            return True
        path = os.path.join(os.path.dirname(self._path), "terminal.jsonl")
        try:
            _durable_append(path, orjson.dumps(record, option=orjson.OPT_SORT_KEYS))
            return True
        except OSError:
            return False

    def read_all(self) -> List[DecisionTelemetry]:
        if self._path is None:
            return []
        raw = _read_bytes(self._path)
        if not raw:
            return []
        out: List[DecisionTelemetry] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(DecisionTelemetry.from_dict(orjson.loads(line)))
            except (orjson.JSONDecodeError, ValueError, TypeError):
                continue
        return out


# --------------------------------------------------------------------------- #
# compute_store_hash — deterministic content hash for experiment config
# --------------------------------------------------------------------------- #
def _without_wall_clock(value: Any) -> Any:
    """Remove non-behavioural wall-clock fields from content-addressing."""
    if isinstance(value, dict):
        return {
            key: _without_wall_clock(item)
            for key, item in value.items()
            if key not in ("timestamp", "updated_at")
        }
    if isinstance(value, list):
        return [_without_wall_clock(item) for item in value]
    return value


def _canonical_bytes(path: str, kind: str) -> bytes:
    raw = _read_bytes(path)
    if not raw:
        return b""
    try:
        if kind == "jsonl":
            docs: List[Any] = []
            for line in raw.splitlines():
                line = line.strip()
                if line:
                    docs.append(_without_wall_clock(orjson.loads(line)))
            # Stable order by first available id field.
            docs.sort(
                key=lambda d: str(
                    d.get("episode_id")
                    or d.get("skill_id")
                    or d.get("guide_id")
                    or d.get("snapshot_id")
                    or ""
                )
            )
            return b"\n".join(
                orjson.dumps(d, option=orjson.OPT_SORT_KEYS) for d in docs
            )
        else:  # json
            data = _without_wall_clock(orjson.loads(raw))
            if isinstance(data, list):
                data.sort(
                    key=lambda d: (
                        str(
                            d.get("skill_id")
                            or d.get("guide_id")
                            or d.get("episode_id")
                            or ""
                        )
                        if isinstance(d, dict)
                        else str(d)
                    )
                )
            return orjson.dumps(data, option=orjson.OPT_SORT_KEYS)
    except (orjson.JSONDecodeError, ValueError, TypeError):
        # Fall back to raw bytes if the file is not parseable.
        return raw


def compute_store_hash(store_dir: str) -> str:
    """Deterministic sha256 over canonical (sorted-orjson) store contents.

    Missing files contribute empty; ordering and whitespace in the source
    files do not affect the hash. Records the exact memory content a run
    used, enabling reproducibility diffs.
    """
    parts: List[str] = []
    for fname, kind in (
        ("episodes.jsonl", "jsonl"),
        ("guides.json", "json"),
        ("skills.json", "json"),
    ):
        path = os.path.join(store_dir, fname)
        parts.append(fname)
        parts.append(_canonical_bytes(path, kind).decode("utf-8", "replace"))
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


__all__ = [
    "ReadOnlyError",
    "StoreSchemaError",
    "StoreHashMismatchError",
    "StoreMutationError",
    "EpisodeStore",
    "GuideStore",
    "SkillStore",
    "TelemetryStore",
    "compute_store_hash",
]
