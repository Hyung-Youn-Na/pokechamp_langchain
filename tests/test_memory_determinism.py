"""Determinism: same inputs -> identical context, fingerprint, and store hash.

Replaces AgenticSTS's ``random.uniform`` jitter with an explicit
``(score, priority, id)`` tie-break, so the same snapshot always yields the
same context.
"""

from __future__ import annotations

from .memory_helpers import (
    SEED_STORE_DIR,
    make_episode,
    make_snapshot,
    write_store,
)

from pokechamp.memory import compute_store_hash, open_read_only_memory_service


def _service(store_dir):
    service, _ = open_read_only_memory_service(
        store_dir,
        telemetry_dir=None,
        git_commit="t",
        experiment_id="t",
        model="t",
        prompt_algo="react",
        source="seed",
        strict_schema=False,  # migration-only read of the tracked v1 fixture
    )
    return service


def test_same_snapshot_yields_identical_context():
    service = _service(SEED_STORE_DIR)
    a = service.retrieve(make_snapshot(turn=20, revealed_opp_moves=("suckerpunch",)))
    b = service.retrieve(make_snapshot(turn=20, revealed_opp_moves=("suckerpunch",)))
    assert a.rendered_context == b.rendered_context
    assert a.working_context.skill_ids == b.working_context.skill_ids
    assert a.working_context.episode_ids == b.working_context.episode_ids
    assert a.working_context.skill_scores == b.working_context.skill_scores
    assert a.estimated_tokens == b.estimated_tokens


def test_snapshot_fingerprint_stable_across_volatile_fields():
    s1 = make_snapshot(snapshot_id="snap-A", timestamp=1.0)
    s2 = make_snapshot(snapshot_id="snap-B", timestamp=2.0)
    # snapshot_id / timestamp / provenance are excluded from the fingerprint.
    assert s1.fingerprint() == s2.fingerprint()


def test_snapshot_fingerprint_changes_with_legal_actions():
    base = make_snapshot(available_actions=("earthquake", "extremespeed"))
    changed = make_snapshot(available_actions=("earthquake", "dragonclaw"))
    assert base.fingerprint() != changed.fingerprint()


def test_store_hash_deterministic_for_seed():
    h1 = compute_store_hash(SEED_STORE_DIR)
    h2 = compute_store_hash(SEED_STORE_DIR)
    assert h1 == h2
    assert len(h1) == 64  # sha256 hex


def test_store_hash_independent_of_jsonl_line_order(tmp_path):
    eps = [
        make_episode(episode_id="ep-1", timestamp=1.0),
        make_episode(episode_id="ep-2", timestamp=2.0),
    ]
    a = tmp_path / "a"
    b = tmp_path / "b"
    write_store(str(a), episodes=eps)
    write_store(str(b), episodes=list(reversed(eps)))  # different on-disk order
    assert compute_store_hash(str(a)) == compute_store_hash(str(b))
