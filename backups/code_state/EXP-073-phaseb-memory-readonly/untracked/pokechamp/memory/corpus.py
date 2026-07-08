"""Eval-manifest exclusion + candidate store for the offline L4 extractor.

Two concerns live here:

  * **Manifest exclusion** — a battle whose ``(player_team_idx,
    opponent_team_idx)`` pairing is part of the *eval* fixed-team manifest must
    never enter the learning corpus (otherwise the agent would train on the
    very matchups it is later evaluated on — a leak). ``load_eval_pairings``
    reads the fixed-team manifest and ``is_eval_battle`` decides per battle.

  * **Candidate store** — a *reviewable*, append-only holding pen for extracted
    ``BattleEpisode`` records, separate from the tracked seed store. It wraps a
    writable ``EpisodeStore`` for ``episodes.jsonl`` plus a ``quarantine.jsonl``
    (records dropped at the validation gate, with a reason) and an atomic
    ``candidate_manifest.json`` (audit). The compatibility gate is re-run on
    every append so two extract runs with different schemas/models/formats
    never silently mix in the same candidate dir (completion condition 3,
    point b).

Phase B never writes to the tracked seed store (``pokechamp/memory/seed/``) —
promotion to seed is a Phase-D human-approval step, out of scope here.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

import orjson

from .config import MEMORY_FORMAT, SCHEMA_VERSION
from .models import BattleEpisode
from .stores import EpisodeStore, _FileLock, _read_bytes, compute_store_hash
from .validation import EXTRACTOR_VERSION, assert_episode_compatible, episode_hash

#: A candidate-store quarantine record (one line of ``quarantine.jsonl``).
QUARANTINE_KEYS: Tuple[str, ...] = (
    "battle_tag",
    "episode_id",
    "reason",
    "record",
    "extractor_version",
)


# --------------------------------------------------------------------------- #
# eval-manifest pairing (B4)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class EvalManifest:
    """Parsed fixed-team eval manifest — the matchups excluded from the corpus.

    ``pairings`` is the set of ``(player_team_idx, opponent_team_idx)`` the eval
    manifest fixes (the i-th player team vs the i-th opponent team). ``player_ids``
    / ``opp_ids`` are the flat team-id sets used by the stricter ``"team"``
    exclude mode.
    """

    pairings: FrozenSet[Tuple[int, int]]
    player_ids: FrozenSet[int]
    opp_ids: FrozenSet[int]
    battle_format: str
    manifest_hash: str
    source_path: str


def _canonical_hash(raw: bytes) -> str:
    """Whitespace-independent sha256 over canonical (sorted-key) JSON."""
    try:
        return hashlib.sha256(
            orjson.dumps(orjson.loads(raw), option=orjson.OPT_SORT_KEYS)
        ).hexdigest()
    except (orjson.JSONDecodeError, ValueError):
        return hashlib.sha256(raw).hexdigest()


def load_eval_pairings(manifest_path: str) -> EvalManifest:
    """Read a fixed-team eval manifest into matchable structures.

    The manifest shape (``fixed-baselines/manifests/*.json``) is::

        {"player": {"indices": [...]}, "opponent": {"indices": [...]},
         "battle_format": "gen9ou", ...}

    ``player.indices[i]`` is paired with ``opponent.indices[i]``; the i-th
    pairing is excluded from the corpus. ``manifest_hash`` is a canonical
    sha256 recorded on the candidate manifest for audit (so a re-extraction
    can prove it excluded the same matchups).
    """
    raw = _read_bytes(manifest_path)
    if not raw:
        raise FileNotFoundError(f"eval manifest not found: {manifest_path}")
    data = orjson.loads(raw)
    player = data.get("player") or {}
    opponent = data.get("opponent") or {}
    p_idx = [int(i) for i in (player.get("indices") or [])]
    o_idx = [int(i) for i in (opponent.get("indices") or [])]
    # zip stops at the shorter list; manifests are co-length, but be robust.
    pairings = frozenset(zip(p_idx, o_idx))
    return EvalManifest(
        pairings=pairings,
        player_ids=frozenset(p_idx),
        opp_ids=frozenset(o_idx),
        battle_format=str(data.get("battle_format", "")),
        manifest_hash=_canonical_hash(raw),
        source_path=os.path.abspath(manifest_path),
    )


def is_eval_battle(
    player_idx: Optional[int],
    opp_idx: Optional[int],
    pairings: FrozenSet[Tuple[int, int]],
    *,
    player_team_ids: Optional[FrozenSet[int]] = None,
    opp_team_ids: Optional[FrozenSet[int]] = None,
    mode: str = "pairing",
) -> bool:
    """Should this battle be excluded from the learning corpus?

    ``mode="pairing"`` (default): exclude iff the exact ``(player_idx,
    opp_idx)`` pairing is one the eval manifest fixes — i.e. the agent would
    be evaluated on it. ``mode="team"`` (stricter opt-in): exclude iff *either*
    team id appears in the eval team-id sets (any matchup involving an eval
    team is held out). A ``None`` team index (free-team run, ``team_mode !=
    fixed``) can never match and returns ``False`` — free-team episodes are
    best-effort and never auto-excluded.
    """
    if player_idx is None or opp_idx is None:
        return False
    pi, oi = int(player_idx), int(opp_idx)
    if mode == "pairing":
        return (pi, oi) in pairings
    if mode == "team":
        pin = pi in (player_team_ids or frozenset())
        oin = oi in (opp_team_ids or frozenset())
        return pin or oin
    raise ValueError(f"unknown exclude_mode: {mode!r}")


# --------------------------------------------------------------------------- #
# candidate store (B3)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class _AppendOutcome:
    status: str  # "appended" | "quarantined"
    detail: Optional[str]  # episode_hash | reason


class CandidateStore:
    """Reviewable holding pen for extracted ``BattleEpisode`` candidates.

    Backed by ``episodes.jsonl`` (appended via a writable ``EpisodeStore``) plus
    ``quarantine.jsonl`` (gate-rejected candidates, with a reason) and an
    atomic ``candidate_manifest.json`` (audit). The compatibility envelope
    (schema / format / battle_format) is **immutable per store**: on first
    creation it is taken from the constructor args, and on re-open of an
    existing candidate dir it is read from the existing manifest so a later
    extract run with a different schema/format can never silently mix in.
    ``allowed_models`` is caller-controlled (per run) — leave it ``None`` to
    accept any model (each record carries its own provenance).
    """

    def __init__(
        self,
        out_dir: str,
        *,
        schema_version: int = SCHEMA_VERSION,
        fmt: str = MEMORY_FORMAT,
        battle_format: Optional[str] = None,
        allowed_models: Optional[Tuple[str, ...]] = None,
    ) -> None:
        self._out_dir = out_dir
        self._ep_store = EpisodeStore(
            os.path.join(out_dir, "episodes.jsonl"), read_only=False
        )
        self._quarantine_path = os.path.join(out_dir, "quarantine.jsonl")
        self._manifest_path = os.path.join(out_dir, "candidate_manifest.json")
        self._allowed_models = allowed_models
        prior = self._read_manifest()
        self._prior_existed = bool(prior)
        # Immutable-per-store envelope: prefer the existing manifest so a
        # later run can't change the store's schema/format under us.
        if prior and "schema_version" in prior:
            self._schema_version = int(prior["schema_version"])
            self._fmt = str(prior.get("format", fmt))
            self._battle_format = prior.get("battle_format", battle_format)
        else:
            self._schema_version = schema_version
            self._fmt = fmt
            self._battle_format = battle_format
        prior_counts = (
            (prior or {}).get("counts", {}) if isinstance(prior, dict) else {}
        )
        self._prior_extracted = int(prior_counts.get("extracted", 0))
        self._prior_excluded = int(prior_counts.get("excluded", 0))
        self._prior_quarantined = int(prior_counts.get("quarantined", 0))
        self._prior_total = int(prior_counts.get("total", 0))
        self._prior_excluded_tags: List[str] = list(
            (prior or {}).get("excluded_battle_tags", [])
        )
        # Per-run accumulators.
        self._appended: List[Dict[str, str]] = (
            []
        )  # {episode_id, battle_tag, episode_hash}
        self._excluded_tags: List[str] = []
        self._quarantined: List[Dict[str, Any]] = []

    # -- internal ----------------------------------------------------------- #
    def _read_manifest(self) -> Optional[Dict[str, Any]]:
        raw = _read_bytes(self._manifest_path)
        if not raw:
            return None
        try:
            data = orjson.loads(raw)
        except (orjson.JSONDecodeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _write_quarantine_line(self, record: Dict[str, Any]) -> None:
        os.makedirs(os.path.dirname(self._quarantine_path) or ".", exist_ok=True)
        with _FileLock(self._quarantine_path + ".lock"):
            with open(self._quarantine_path, "ab") as fh:
                fh.write(orjson.dumps(record, option=orjson.OPT_SORT_KEYS))
                fh.write(b"\n")

    # -- public ------------------------------------------------------------- #
    @property
    def out_dir(self) -> str:
        return self._out_dir

    @property
    def schema_version(self) -> int:
        return self._schema_version

    @property
    def fmt(self) -> str:
        return self._fmt

    @property
    def battle_format(self) -> Optional[str]:
        return self._battle_format

    def record_excluded(self, battle_tag: str) -> None:
        """Record a battle skipped by manifest exclusion (no episode built)."""
        self._excluded_tags.append(battle_tag)

    def record_quarantine(
        self,
        battle_tag: str,
        episode_id: str,
        reason: str,
        record: Any = None,
    ) -> None:
        """Record a candidate dropped before/at the validation gate."""
        entry = {
            "battle_tag": battle_tag,
            "episode_id": episode_id,
            "reason": reason,
            "record": record,
            "extractor_version": EXTRACTOR_VERSION,
        }
        self._quarantined.append(entry)
        self._write_quarantine_line(entry)

    def append_episode(
        self, ep: BattleEpisode, ep_hash: Optional[str] = None
    ) -> _AppendOutcome:
        """Append an episode, re-running the compatibility gate (point b).

        On a gate failure the candidate is routed to ``quarantine.jsonl`` with
        a reason and ``episodes.jsonl`` is untouched. Returns the outcome so
        the extractor can tally. ``ep_hash`` is computed once by the extractor
        (used for both the manifest and determinism) and passed in to avoid a
        second canonical serialization.
        """
        h = ep_hash if ep_hash is not None else episode_hash(ep)
        try:
            assert_episode_compatible(
                ep,
                schema_version=self._schema_version,
                fmt=self._fmt,
                battle_format=self._battle_format,
                allowed_models=self._allowed_models,
            )
        except ValueError as exc:
            reason = str(exc)
            self.record_quarantine(
                ep.battle_tag, ep.episode_id, f"compat: {reason}", ep.to_dict()
            )
            return _AppendOutcome("quarantined", reason)
        self._ep_store.append(ep)
        self._appended.append(
            {
                "episode_id": ep.episode_id,
                "battle_tag": ep.battle_tag,
                "episode_hash": h,
            }
        )
        return _AppendOutcome("appended", h)

    def write_manifest(self, meta: Dict[str, Any]) -> Dict[str, Any]:
        """Atomically write ``candidate_manifest.json`` (audit + counts).

        ``meta`` carries the run provenance the extractor assembled (source run
        dir/json, git commit/branch, model, prompt_algo, eval manifest +
        hash, exclude mode, n_processed). Counts merge with a prior manifest
        if the candidate dir already existed (cumulative audit).
        """
        n_processed = int(meta.get("n_processed", 0))
        this_extracted = len(self._appended)
        this_excluded = len(self._excluded_tags)
        this_quarantined = len(self._quarantined)
        manifest: Dict[str, Any] = {
            "extractor_version": EXTRACTOR_VERSION,
            "extracted_at": meta.get("extracted_at", ""),
            "source_run_dir": meta.get("source_run_dir", ""),
            "source_run_json": meta.get("source_run_json", ""),
            "source_git_commit": meta.get("source_git_commit", ""),
            "source_git_branch": meta.get("source_git_branch", ""),
            "model": meta.get("model", ""),
            "prompt_algo": meta.get("prompt_algo", ""),
            "battle_format": self._battle_format,
            "schema_version": self._schema_version,
            "format": self._fmt,
            "allowed_models": (
                list(self._allowed_models) if self._allowed_models else None
            ),
            "eval_manifest": meta.get("eval_manifest", ""),
            "eval_manifest_hash": meta.get("eval_manifest_hash", ""),
            "exclude_mode": meta.get("exclude_mode", "pairing"),
            "counts": {
                "extracted": self._prior_extracted + this_extracted,
                "excluded": self._prior_excluded + this_excluded,
                "quarantined": self._prior_quarantined + this_quarantined,
                "total": self._prior_total + n_processed,
            },
            "this_run": {
                "extracted": this_extracted,
                "excluded": this_excluded,
                "quarantined": this_quarantined,
                "total": n_processed,
            },
            "excluded_battle_tags": list(
                dict.fromkeys(self._prior_excluded_tags + self._excluded_tags)
            ),
            "quarantined": list(self._quarantined),
            "extracted_episodes": list(self._appended),
            "candidate_store_hash": compute_store_hash(self._out_dir),
            "prior_manifest_existed": self._prior_existed,
        }
        os.makedirs(os.path.dirname(self._manifest_path) or ".", exist_ok=True)
        with _FileLock(self._manifest_path + ".lock"):
            tmp = self._manifest_path + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(
                    orjson.dumps(
                        manifest, option=orjson.OPT_INDENT_2 | orjson.OPT_SORT_KEYS
                    )
                )
            os.replace(tmp, self._manifest_path)
        return manifest


__all__ = [
    "EvalManifest",
    "load_eval_pairings",
    "is_eval_battle",
    "CandidateStore",
    "QUARANTINE_KEYS",
]
