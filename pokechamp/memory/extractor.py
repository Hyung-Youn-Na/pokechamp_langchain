"""Legacy offline L4 extractor for pre-evolution candidate review.

Runs **outside** the gameplay process (the roadmap's "extractor is outside
gameplay" rule): it reads a finished run's ``experiment_*.json`` +
``memory/decisions.jsonl`` and produces deterministic ``BattleEpisode``
candidates in a *reviewable* candidate store, never the tracked seed store.
These historical result-only records do not satisfy the strict memory-v2
promotion contract (which requires 1--3 public decision transitions).  The
AgenticSTS lineage path uses :mod:`pokechamp.memory.evolution` instead; strict
stores reject this extractor's records, so they cannot be injected by mistake.

Determinism (completion condition 1) comes from:

  * the join — ``decisions.jsonl`` distinct ``battle_tag`` order (file order,
    the same append loop that wrote ``battles[]``) maps positionally to
    ``battles[]``;
  * ``episode_id`` derived from the *stable* team-pairing
    ``(player_team_idx, opponent_team_idx, battle_format)``, not the drifting
    Showdown ``battle_tag``;
  * :func:`episode_hash` stripping the volatile ``episode_id`` / ``timestamp``
    / ``provenance``.

Fail-open (Phase A philosophy): a per-battle validation failure
(oracle-leak, schema/model/format mismatch, missing snapshot) routes the
candidate to ``quarantine.jsonl`` with a reason — the extractor never crashes
on a bad candidate, only on a structural join mismatch (which makes mapping
impossible). Eval-manifest pairings are excluded before an episode is built.
"""

from __future__ import annotations

import glob
import hashlib
import os
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Optional, Tuple

import orjson

from .config import MEMORY_FORMAT, SCHEMA_VERSION
from .corpus import CandidateStore, EvalManifest, is_eval_battle, load_eval_pairings
from .keys import matchup_key, normalize_species, opponent_team_key
from .models import BattleEpisode, Provenance
from .stores import _read_bytes
from .validation import (
    EXTRACTOR_VERSION,
    assert_episode_no_oracle_fields,
    assert_snapshot_no_oracle,
    episode_hash,
)

#: Default candidate output dir (sibling of the run's ``memory/`` telemetry).
_DEFAULT_OUT_SUBDIR = os.path.join("memory", "candidates")


# --------------------------------------------------------------------------- #
# result containers
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class RunArtifacts:
    """A loaded run: the experiment JSON + parsed decision rows."""

    run_json: Dict[str, Any]
    decisions: List[Dict[str, Any]]
    run_json_path: str
    decisions_path: str


@dataclass(frozen=True, slots=True)
class ExtractionResult:
    """Outcome of one :func:`extract_run` call (written or dry-run)."""

    run_dir: str
    out_dir: str
    episodes: List[BattleEpisode]
    excluded_battle_tags: List[str]
    quarantined: List[Dict[str, Any]]
    candidate_manifest: Dict[str, Any]
    extractor_version: str
    n_decisions: int
    dry_run: bool


# --------------------------------------------------------------------------- #
# coercion helpers (the experiment JSON writer is mostly native-typed, but be
# robust to a stringified variant)
# --------------------------------------------------------------------------- #
def _to_int(v: Any, default: int = 0) -> int:
    if v is None or v == "":
        return default
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _to_opt_int(v: Any) -> Optional[int]:
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _to_bool(v: Any) -> bool:
    if v is None or v == "":
        return False
    try:
        return bool(int(v))
    except (TypeError, ValueError):
        return bool(v)


def _to_float(v: Any, default: float = 0.0) -> float:
    if v is None or v == "":
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- #
# run loading
# --------------------------------------------------------------------------- #
def find_run_json(run_dir: str) -> str:
    """Locate the single ``experiment_*.json`` in *run_dir*.

    Zero matches → ``FileNotFoundError``; more than one → ``ValueError`` (an
    ambiguous run dir cannot be joined). The runner names files
    ``experiment_<algo>_<backend>_<timestamp>.json``.
    """
    matches = sorted(glob.glob(os.path.join(run_dir, "experiment_*.json")))
    if not matches:
        raise FileNotFoundError(f"no experiment_*.json in run_dir: {run_dir}")
    if len(matches) > 1:
        raise ValueError(
            f"ambiguous run_dir {run_dir}: {len(matches)} experiment_*.json "
            f"files ({[os.path.basename(m) for m in matches]})"
        )
    return matches[0]


def load_run_artifacts(run_dir: str) -> RunArtifacts:
    """Load the run JSON + ``memory/decisions.jsonl`` (absent → ``[]``).

    An off-mode run (``--memory_mode off``) writes no ``decisions.jsonl``; the
    extractor then yields an empty corpus (no episodes), which is the correct
    outcome — there is nothing to learn from a run that never recorded
    per-decision state. Corrupt decision lines are skipped (fail-open).
    """
    run_json_path = find_run_json(run_dir)
    raw = _read_bytes(run_json_path)
    if not raw:
        raise FileNotFoundError(f"empty/missing run JSON: {run_json_path}")
    run_json = orjson.loads(raw)
    decisions_path = os.path.join(run_dir, "memory", "decisions.jsonl")
    decisions: List[Dict[str, Any]] = []
    draw = _read_bytes(decisions_path)
    if draw:
        for line in draw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = orjson.loads(line)
                if isinstance(row, dict):
                    decisions.append(row)
            except (orjson.JSONDecodeError, ValueError):
                continue  # skip corrupt line
    return RunArtifacts(
        run_json=run_json,
        decisions=decisions,
        run_json_path=run_json_path,
        decisions_path=decisions_path,
    )


# --------------------------------------------------------------------------- #
# join — distinct battle_tag (file order) <-> battles[] positional index
# --------------------------------------------------------------------------- #
def join_battles_to_tags(
    battles: List[Dict[str, Any]], decisions: List[Dict[str, Any]]
) -> List[Tuple[int, str, Dict[str, Any], List[Dict[str, Any]]]]:
    """Map each battle to its decision rows by ``battle_tag`` file order.

    Returns ``(battle_idx, battle_tag, battle_dict, rows)`` triples in battle
    order. The distinct ``battle_tag`` values appear in ``decisions.jsonl``
    file order, which is the same append loop that wrote ``battles[]``, so the
    i-th tag corresponds to ``battles[i]``. A count mismatch (different numbers
    of tags vs battles, when decisions exist) is a structural error and
    raises — silent mis-mapping is worse than failing loud. Empty decisions
    (off-mode) yields ``[]`` (empty corpus), regardless of ``battles``.
    """
    if not decisions:
        return []
    tags: List[str] = []
    rows_by_tag: Dict[str, List[Dict[str, Any]]] = {}
    for row in decisions:
        tag = str(row.get("battle_tag", ""))
        if not tag:
            continue
        if tag not in rows_by_tag:
            rows_by_tag[tag] = []
            tags.append(tag)
        rows_by_tag[tag].append(row)
    if len(tags) != len(battles):
        raise ValueError(
            f"join mismatch: {len(tags)} distinct battle_tags vs "
            f"{len(battles)} battles — cannot map positions"
        )
    return [(i, tags[i], battles[i], rows_by_tag[tags[i]]) for i in range(len(battles))]


# --------------------------------------------------------------------------- #
# episode construction
# --------------------------------------------------------------------------- #
def build_episode_provenance(run_json: Dict[str, Any]) -> Provenance:
    """Build the live provenance stamped on every episode of this run."""
    config = run_json.get("config", {}) or {}
    meta = run_json.get("meta", {}) or {}
    return Provenance(
        schema_version=SCHEMA_VERSION,
        format=MEMORY_FORMAT,
        model=str(config.get("backend", "")),
        prompt_algo=str(config.get("algorithm", "")),
        git_commit=str(meta.get("git_commit", "")),
        experiment_id=f"langchain-{config.get('algorithm', '')}",
        source_battle_tag="",
        source="live",
    )


def _episode_id(
    player_idx: Optional[int],
    opp_idx: Optional[int],
    battle_tag: str,
    battle_format: str,
) -> str:
    """Stable id from the team-pairing (or battle_tag fallback for free-team)."""
    if player_idx is not None and opp_idx is not None:
        key = f"{player_idx}|{opp_idx}@{battle_format}"
    else:
        # Free-team run (team_mode != fixed): idx is None, fall back to the
        # tag. Best-effort stability — determinism is guaranteed only for
        # fixed-team runs.
        key = f"{battle_tag}@{battle_format}"
    return "live-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def build_episode(
    battle_idx: int,
    battle_tag: str,
    battle: Dict[str, Any],
    decision_rows: List[Dict[str, Any]],
    provenance: Provenance,
    battle_format: str,
) -> BattleEpisode:
    """Deterministically build a ``BattleEpisode`` from one battle's rows.

    Assumes every row carries a non-None ``snapshot`` (the caller quarantines
    missing-snapshot battles first) and that the snapshot is already
    oracle-sanitized (the caller re-validates). Field derivation:

      * ``matchup_key`` — from the lead row (min ``(turn, decision_index)``)
        via :func:`keys.matchup_key` (recomputed, not trusting the stored
        field);
      * ``opponent_team_key`` — sorted union of revealed opponent species
        across all rows (the full revealed team by battle end);
      * ``public_snapshot_summary`` — ``final_active`` from the last
        chronological row, ``opp_revealed_species`` the sorted union;
      * ``episode_id`` — from the stable team-pairing (see :func:`_episode_id`).
    """
    player_idx = _to_opt_int(battle.get("player_team_idx"))
    opp_idx = _to_opt_int(battle.get("opponent_team_idx"))

    # Order rows chronologically (turn, then decision_index within a turn).
    ordered = sorted(
        decision_rows,
        key=lambda r: (
            _to_int(r.get("turn")),
            _to_int(r.get("decision_index")),
        ),
    )
    lead = ordered[0]
    last = ordered[-1]
    lead_snap = lead.get("snapshot") or {}
    last_snap = last.get("snapshot") or {}

    active_species = str(lead_snap.get("active_species", ""))
    opp_species = str(lead_snap.get("opponent_active_species", ""))
    mk = matchup_key(active_species, opp_species, battle_format)

    revealed_union: List[str] = []
    seen_species: set = set()
    for row in ordered:
        snap = row.get("snapshot") or {}
        for sp in snap.get("revealed_opponent_species") or []:
            ns = normalize_species(str(sp))
            if ns and ns not in seen_species:
                seen_species.add(ns)
                revealed_union.append(str(sp))
    otk = opponent_team_key(sorted(revealed_union), battle_format)

    skill_ids: set = set()
    ep_ids: set = set()
    for row in ordered:
        for sid in row.get("retrieved_skill_ids") or []:
            if sid:
                skill_ids.add(str(sid))
        for eid in row.get("retrieved_episode_ids") or []:
            if eid:
                ep_ids.add(str(eid))

    won = _to_bool(battle.get("won"))
    summary = {
        "final_active": str(last_snap.get("active_species", "")),
        "opp_revealed_species": sorted(revealed_union),
    }

    return BattleEpisode(
        episode_id=_episode_id(player_idx, opp_idx, battle_tag, battle_format),
        battle_tag=battle_tag,
        battle_format=battle_format,
        matchup_key=mk,
        opponent_team_key=otk,
        decision_count=len(decision_rows),
        turns=_to_int(battle.get("turns")),
        won=won,
        terminal_reason="win" if won else "loss",
        retrieved_skill_ids=tuple(sorted(skill_ids)),
        retrieved_episode_ids=tuple(sorted(ep_ids)),
        public_snapshot_summary=summary,
        timestamp=_to_float(lead.get("timestamp")),
        provenance=replace(provenance, source_battle_tag=battle_tag),
    )


# --------------------------------------------------------------------------- #
# the run
# --------------------------------------------------------------------------- #
def extract_run(
    run_dir: str,
    *,
    out_dir: Optional[str] = None,
    eval_manifest: Optional[str] = None,
    exclude_mode: str = "pairing",
    allowed_models: Optional[Tuple[str, ...]] = None,
    dry_run: bool = False,
) -> ExtractionResult:
    """Extract deterministic episode candidates from a finished run.

    Reads ``run_dir`` (the battle-log dir with ``experiment_*.json`` +
    ``memory/decisions.jsonl``), excludes eval-manifest pairings, validates
    each candidate (oracle-leak + schema/model/format), and writes the
    survivors to a candidate store at ``out_dir`` (default
    ``<run_dir>/memory/candidates``) — or, when ``dry_run`` is set, tallies
    them in-memory without writing.

    ``eval_manifest`` is the fixed-team manifest path; battles whose
    ``(player_team_idx, opponent_team_idx)`` pairing it fixes are excluded
    (``exclude_mode="pairing"``, default) so the agent never trains on the
    matchups it is evaluated on. ``allowed_models`` (when given) gates the
    candidate store to exactly those backend strings.
    """
    artifacts = load_run_artifacts(run_dir)
    config = artifacts.run_json.get("config", {}) or {}
    meta = artifacts.run_json.get("meta", {}) or {}
    battle_format = str(config.get("battle_format", ""))
    base_provenance = build_episode_provenance(artifacts.run_json)

    out = out_dir or os.path.join(run_dir, _DEFAULT_OUT_SUBDIR)

    em: Optional[EvalManifest] = None
    if eval_manifest:
        em = load_eval_pairings(eval_manifest)

    pairs = em.pairings if em is not None else frozenset()
    p_ids = em.player_ids if em is not None else frozenset()
    o_ids = em.opp_ids if em is not None else frozenset()

    store: Optional[CandidateStore] = None
    if not dry_run:
        store = CandidateStore(
            out,
            battle_format=battle_format or None,
            allowed_models=allowed_models,
        )

    battles = artifacts.run_json.get("battles", []) or []
    joined = join_battles_to_tags(battles, artifacts.decisions)

    episodes: List[BattleEpisode] = []
    excluded_tags: List[str] = []
    quarantined: List[Dict[str, Any]] = []

    def _quarantine(
        battle_tag: str, episode_id: str, reason: str, record: Any = None
    ) -> None:
        entry = {
            "battle_tag": battle_tag,
            "episode_id": episode_id,
            "reason": reason,
            "record": record,
            "extractor_version": EXTRACTOR_VERSION,
        }
        quarantined.append(entry)
        if store is not None:
            store.record_quarantine(battle_tag, episode_id, reason, record)

    for battle_idx, battle_tag, battle, rows in joined:
        player_idx = _to_opt_int(battle.get("player_team_idx"))
        opp_idx = _to_opt_int(battle.get("opponent_team_idx"))

        # (1) eval-manifest exclusion — never learn from evaluated matchups.
        if is_eval_battle(
            player_idx,
            opp_idx,
            pairs,
            player_team_ids=p_ids,
            opp_team_ids=o_ids,
            mode=exclude_mode,
        ):
            excluded_tags.append(battle_tag)
            if store is not None:
                store.record_excluded(battle_tag)
            continue

        # (2) missing snapshot (stale pre-Phase-B log) — cannot rebuild state.
        if any(r.get("snapshot") is None for r in rows):
            _quarantine(battle_tag, "", "missing_snapshot")
            continue

        # (3) per-row oracle-leak re-validation via the read contract.
        leak_reason: Optional[str] = None
        for r in rows:
            try:
                assert_snapshot_no_oracle(r.get("snapshot"))
            except Exception as exc:  # OracleLeakError or malformation
                leak_reason = f"oracle_leak: {exc}"
                break
        if leak_reason is not None:
            _quarantine(battle_tag, "", leak_reason)
            continue

        # (4) per-tag count cross-check vs the runner's aggregate (diagnostic).
        mem_total = (battle.get("memory") or {}).get("memory_decisions_total")
        if mem_total is not None and _to_int(mem_total) != len(rows):
            _quarantine(
                battle_tag,
                "",
                f"decision_count_mismatch: rows={len(rows)} total={_to_int(mem_total)}",
            )
            continue

        # (5) build + episode-level oracle check.
        ep = build_episode(
            battle_idx, battle_tag, battle, rows, base_provenance, battle_format
        )
        try:
            assert_episode_no_oracle_fields(ep)
        except Exception as exc:
            _quarantine(battle_tag, ep.episode_id, f"oracle_leak_summary: {exc}")
            continue

        # (6) append (re-runs the schema/model/format compat gate).
        h = episode_hash(ep)
        if store is not None:
            outcome = store.append_episode(ep, h)
            if outcome.status == "quarantined":
                # Store already recorded the quarantine line.
                quarantined.append(
                    {
                        "battle_tag": battle_tag,
                        "episode_id": ep.episode_id,
                        "reason": f"compat: {outcome.detail}",
                        "record": None,
                        "extractor_version": EXTRACTOR_VERSION,
                    }
                )
                continue
        episodes.append(ep)

    # manifest
    manifest_meta = {
        "promotion_eligible": False,
        "episode_contract": "legacy-result-only",
        "extracted_at": str(artifacts.run_json.get("timestamp", "")),
        "source_run_dir": os.path.abspath(run_dir),
        "source_run_json": os.path.abspath(artifacts.run_json_path),
        "source_git_commit": str(meta.get("git_commit", "")),
        "source_git_branch": str(meta.get("git_branch", "")),
        "model": str(config.get("backend", "")),
        "prompt_algo": str(config.get("algorithm", "")),
        "eval_manifest": os.path.abspath(eval_manifest) if eval_manifest else "",
        "eval_manifest_hash": em.manifest_hash if em is not None else "",
        "exclude_mode": exclude_mode,
        "n_processed": len(joined),
    }
    if store is not None:
        candidate_manifest = store.write_manifest(manifest_meta)
    else:
        # dry-run: build a manifest dict without writing files.
        this_counts = {
            "extracted": len(episodes),
            "excluded": len(excluded_tags),
            "quarantined": len(quarantined),
            "total": len(joined),
        }
        candidate_manifest = {
            "extractor_version": EXTRACTOR_VERSION,
            "dry_run": True,
            "counts": this_counts,
            "this_run": this_counts,  # dry-run has no prior -> this_run == counts
            "excluded_battle_tags": list(excluded_tags),
            "quarantined": list(quarantined),
            "extracted_episodes": [
                {
                    "episode_id": ep.episode_id,
                    "battle_tag": ep.battle_tag,
                    "episode_hash": episode_hash(ep),
                }
                for ep in episodes
            ],
            **manifest_meta,
        }

    return ExtractionResult(
        run_dir=run_dir,
        out_dir=out,
        episodes=episodes,
        excluded_battle_tags=excluded_tags,
        quarantined=quarantined,
        candidate_manifest=candidate_manifest,
        extractor_version=EXTRACTOR_VERSION,
        n_decisions=len(artifacts.decisions),
        dry_run=dry_run,
    )


__all__ = [
    "RunArtifacts",
    "ExtractionResult",
    "find_run_json",
    "load_run_artifacts",
    "join_battles_to_tags",
    "build_episode_provenance",
    "build_episode",
    "extract_run",
]
