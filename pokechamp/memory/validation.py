"""Offline validation gates for Phase-B episode extraction (pure, no I/O).

The three Phase-B completion conditions are enforced here:

  (1) fixture-replay episode-hash determinism — :func:`episode_hash` strips the
      volatile ``episode_id`` / ``timestamp`` / ``provenance`` (mirrors
      :meth:`BattleMemorySnapshot.fingerprint`), so two extractions of the
      same fixture produce the same hash;
  (2) oracle-only value → validation fails — :func:`assert_snapshot_no_oracle`
      (per-decision, re-runs the read contract via
      ``BattleMemorySnapshot.from_dict``) and :func:`assert_episode_no_oracle_fields`
      (per-episode, scans the public summary); both raise :class:`OracleLeakError`;
  (3) different schema/model/format don't auto-mix —
      :func:`assert_episode_compatible` raises ``ValueError`` on any provenance
      /format/model mismatch. This is the gate ``CLAUDE.md`` claims
      ``SCHEMA_VERSION`` enforces on ``from_dict`` but does not
      (``Provenance.from_dict`` only defaults; ``BattleEpisode.from_dict`` never
      inspects ``schema_version``).

All gates raise on a hard failure; the offline extractor catches and
*quarantines* the candidate with a reason (fail-open — an extractor crash must
never break a run, only drop a candidate to ``quarantine.jsonl``).
"""

from __future__ import annotations

import hashlib
from typing import Any, Dict, List, Optional, Tuple

import orjson

from .config import MEMORY_FORMAT, SCHEMA_VERSION
from .models import BattleEpisode, BattleMemorySnapshot
from .public_info import FORBIDDEN_BATTLE_FIELDS, OracleLeakError

#: Version stamp recorded on every candidate manifest + quarantine record so a
#: future extractor change can be detected (and a candidate re-extracted).
EXTRACTOR_VERSION: str = "pokechamp-extractor-v1"


# --------------------------------------------------------------------------- #
# oracle-leak gates (completion condition 2)
# --------------------------------------------------------------------------- #
def _find_forbidden(d: Any) -> List[str]:
    """Collect forbidden/oracle-prefixed keys anywhere in a nested structure.

    Recurses through dicts/lists/tuples. Returns key paths like ``"a.b"``,
    ``"[0].c"`` so the failure reason is auditable. A clean structure returns
    ``[]``.
    """
    bad: List[str] = []

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                ks = str(k)
                child = ks if not path else f"{path}.{ks}"
                if ks in FORBIDDEN_BATTLE_FIELDS or ks.startswith("oracle_"):
                    bad.append(child)
                _walk(v, child)
        elif isinstance(node, (list, tuple)):
            for i, v in enumerate(node):
                _walk(v, f"{path}[{i}]" if path else f"[{i}]")

    _walk(d, "")
    return bad


def assert_snapshot_no_oracle(snapshot: Optional[Dict[str, Any]]) -> None:
    """Re-validate a persisted per-decision snapshot via the read contract.

    A recursive scan rejects forbidden or ``oracle_*`` keys anywhere in the
    persisted structure, then ``BattleMemorySnapshot.from_dict`` re-runs the
    typed read contract. ``None`` passes — a stale (pre-Phase-B) row has no
    snapshot and is quarantined by the extractor with reason
    ``"missing_snapshot"`` separately. A non-dict value is a hard
    malformation, surfaced as :class:`OracleLeakError` so the extractor can
    route it to ``quarantine.jsonl`` with a clear reason.
    """
    if snapshot is None:
        return
    if not isinstance(snapshot, dict):
        raise OracleLeakError(f"snapshot is not a dict: {type(snapshot).__name__}")
    bad = _find_forbidden(snapshot)
    if bad:
        raise OracleLeakError(f"forbidden fields in snapshot: {sorted(bad)}")
    # Re-runs assert_no_oracle_fields internally; raises OracleLeakError.
    BattleMemorySnapshot.from_dict(snapshot)


def assert_episode_no_oracle_fields(ep: BattleEpisode) -> None:
    """Reject oracle-only values in all embedded episode public state.

    The episode's own ``won`` / ``terminal_reason`` are *legitimate* outcome
    fields (a finished battle's result is public) and are never scanned.
    The summary and each decision segment's source/next public snapshots are
    scanned recursively for forbidden battle fields or ``oracle_`` keys.
    A clean episode passes silently.
    """
    bad = _find_forbidden(ep.public_snapshot_summary)
    for index, segment in enumerate(ep.decision_segments):
        bad.extend(
            f"decision_segments[{index}].public_snapshot.{path}"
            for path in _find_forbidden(segment.public_snapshot)
        )
        bad.extend(
            f"decision_segments[{index}].next_public_snapshot.{path}"
            for path in _find_forbidden(segment.next_public_snapshot)
        )
    if bad:
        raise OracleLeakError(f"forbidden fields in episode summary: {sorted(bad)}")


# --------------------------------------------------------------------------- #
# compatibility gate (completion condition 3)
# --------------------------------------------------------------------------- #
def assert_episode_compatible(
    ep: BattleEpisode,
    *,
    schema_version: int = SCHEMA_VERSION,
    fmt: str = MEMORY_FORMAT,
    battle_format: Optional[str] = None,
    allowed_models: Optional[Tuple[str, ...]] = None,
) -> None:
    """Reject episodes whose provenance/format/model do not match the store.

    Raises ``ValueError`` on any mismatch so a candidate store never silently
    mixes records from a different schema, memory format, battle format, or
    (when ``allowed_models`` is given) model. ``allowed_models=None`` leaves
    the model unchecked — useful when a review store legitimately accumulates
    several models, each carrying its own provenance.
    """
    if ep.provenance.schema_version != schema_version:
        raise ValueError(
            f"schema_version mismatch: episode={ep.provenance.schema_version} "
            f"expected={schema_version}"
        )
    if ep.provenance.format != fmt:
        raise ValueError(
            f"format mismatch: episode={ep.provenance.format!r} " f"expected={fmt!r}"
        )
    if battle_format is not None and ep.battle_format != battle_format:
        raise ValueError(
            f"battle_format mismatch: episode={ep.battle_format!r} "
            f"expected={battle_format!r}"
        )
    if allowed_models is not None and ep.provenance.model not in allowed_models:
        raise ValueError(
            f"model mismatch: episode={ep.provenance.model!r} not in "
            f"{tuple(allowed_models)}"
        )


# --------------------------------------------------------------------------- #
# deterministic episode hash (completion condition 1)
# --------------------------------------------------------------------------- #
def episode_hash(ep: BattleEpisode) -> str:
    """Stable sha256 over the canonical episode, excluding volatile fields.

    Mirrors :meth:`BattleMemorySnapshot.fingerprint` (which strips
    ``snapshot_id`` / ``timestamp`` / ``provenance``): ``episode_id`` is a
    label derived from the stable team-pairing, ``timestamp`` is wall-clock,
    and ``provenance`` is an origin stamp that varies by model/commit — all
    removed so two extractions of the same fixture hash identically. Nested
    containers are canonicalized via ``orjson.OPT_SORT_KEYS`` (recursive) and
    tuples/lists are emitted in build order (the extractor sorts the
    order-sensitive ones, e.g. ``retrieved_skill_ids``).
    """
    payload = ep.to_dict()
    for k in ("episode_id", "timestamp", "provenance"):
        payload.pop(k, None)
    return hashlib.sha256(
        orjson.dumps(payload, option=orjson.OPT_SORT_KEYS)
    ).hexdigest()


__all__ = [
    "EXTRACTOR_VERSION",
    "assert_snapshot_no_oracle",
    "assert_episode_no_oracle_fields",
    "assert_episode_compatible",
    "episode_hash",
]
