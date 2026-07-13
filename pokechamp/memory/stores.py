"""JSONL/JSON stores with atomic writes, file locking, and read-only guards.

Phase A opens the episode/guide/skill stores **read-only** (the seed store is
tracked in the repo; a run-time experiment store under ``.temp/`` is
gitignored). The only thing Phase A writes is the per-decision
``decisions.jsonl`` telemetry (``TelemetryStore``), which is fail-open: a
missing/unwritable telemetry dir never breaks a battle.

Every read path is fail-open: a missing or corrupt file yields an empty
result, never an exception that escapes the service. Mutators on a
read-only store raise ``ReadOnlyError`` — in Phase A they are simply never
called (``finalize_battle`` is a stub), but the guard keeps future phases
honest.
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


class _FileLock:
    """POSIX ``fcntl.flock`` exclusive lock on a sidecar ``.lock`` file.

    Falls back to a no-op on platforms without ``fcntl`` or when the lock
    file is unwritable (e.g. a read-only tracked seed dir) — Phase A reads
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
    ) -> None:
        self._path = path
        self._read_only = read_only
        # When set, ``all``/``query`` silently drop records whose provenance
        # schema_version does not match — a soft gate for the future promotion
        # path (reading a candidate store that may mix schemas). ``None``
        # (default) accepts everything, so the seed read path is unchanged.
        self._expected_schema_version = expected_schema_version

    def _passes_schema_gate(self, ep: BattleEpisode) -> bool:
        if self._expected_schema_version is None:
            return True
        return ep.provenance.schema_version == self._expected_schema_version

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
                ep = BattleEpisode.from_dict(d)
            except (orjson.JSONDecodeError, KeyError, ValueError, TypeError):
                continue  # skip corrupt line
            if not self._passes_schema_gate(ep):
                continue  # soft schema gate (future promotion path)
            out.append(ep)
        return out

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
        eps.sort(key=lambda e: e.timestamp, reverse=True)
        if limit is not None:
            eps = eps[:limit]
        return eps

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

    def __init__(self, path: str, read_only: bool = True) -> None:
        self._path = path
        self._read_only = read_only

    def _load(self) -> Dict[str, Dict[str, Any]]:
        raw = _read_bytes(self._path)
        if not raw:
            return {}
        try:
            data = orjson.loads(raw)
        except (orjson.JSONDecodeError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return data

    def all(self) -> List[MatchupGuide]:
        out: List[MatchupGuide] = []
        for key, val in self._load().items():
            if not isinstance(val, dict):
                continue
            try:
                out.append(MatchupGuide.from_dict(val))
            except (KeyError, ValueError, TypeError):
                continue
        return out

    def get(self, matchup_key: str) -> Optional[MatchupGuide]:
        data = self._load()
        val = data.get(matchup_key)
        if not isinstance(val, dict):
            return None
        try:
            guide = MatchupGuide.from_dict(val)
        except (KeyError, ValueError, TypeError):
            return None
        if guide.confidence < GUIDE_CONFIDENCE_THRESHOLD:
            return None
        return guide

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

    def __init__(self, path: str, read_only: bool = True) -> None:
        self._path = path
        self._read_only = read_only

    def _load(self) -> List[Dict[str, Any]]:
        raw = _read_bytes(self._path)
        if not raw:
            return []
        try:
            data = orjson.loads(raw)
        except (orjson.JSONDecodeError, ValueError):
            return []
        if not isinstance(data, list):
            return []
        return [d for d in data if isinstance(d, dict)]

    def all(self) -> List[Skill]:
        out: List[Skill] = []
        for d in self._load():
            try:
                out.append(Skill.from_dict(d))
            except (KeyError, ValueError, TypeError):
                continue
        return out

    def query(
        self,
        snapshot,
        category: Optional[str] = None,
        limit: int = L5_MAX_ITEMS,
    ) -> List[Tuple[Skill, float]]:
        """Return ``(skill, score)`` for triggered, active skills.

        Deterministic tie-break ``(score, priority, skill_id)`` replaces
        AgenticSTS's ``random.uniform`` jitter (Phase A determinism). Seed
        skills get a slot guarantee (``min(3, avail)``) before non-seed
        skills (``min(2, avail)``); remaining slots fill by score.
        """
        matched: List[Tuple[Skill, float]] = []
        for skill in self.all():
            if skill.status != "active":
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
        seed = [kv for kv in matched if kv[0].provenance.source == "seed"]
        nonseed = [kv for kv in matched if kv[0].provenance.source != "seed"]
        result: List[Tuple[Skill, float]] = []
        seen: set[str] = set()

        def _take(kv_list: List[Tuple[Skill, float]], cap: int) -> None:
            for skill, score in kv_list:
                if len(result) >= limit:
                    return
                if skill.skill_id in seen:
                    continue
                seen.add(skill.skill_id)
                result.append((skill, score))
                if len(result) >= cap:
                    return

        # Guarantee seed coverage first, then non-seed, then fill by score.
        _take(seed, min(3, limit))
        _take(nonseed, min(2, limit))
        _take(matched, limit)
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
                        [s.to_dict() for s in skills],
                        option=orjson.OPT_INDENT_2 | orjson.OPT_SORT_KEYS,
                    )
                )
            os.replace(tmp, self._path)


# --------------------------------------------------------------------------- #
# TelemetryStore — read-write JSONL of per-decision records (fail-open)
# --------------------------------------------------------------------------- #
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
            os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
            with open(self._path, "ab") as fh:
                fh.write(orjson.dumps(record.to_dict()))
                fh.write(b"\n")
            return True
        except OSError:
            # Fail-open: telemetry is best-effort; never break a battle.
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
                    docs.append(orjson.loads(line))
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
            return orjson.dumps(orjson.loads(raw), option=orjson.OPT_SORT_KEYS)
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
    "EpisodeStore",
    "GuideStore",
    "SkillStore",
    "TelemetryStore",
    "compute_store_hash",
]
