from __future__ import annotations

import hashlib
import json
import os

import pytest

from pokechamp.memory.evolution.gates import (
    BuiltinPokemonMechanicsValidator,
    NormalizedContradictionDetector,
    duplicate_gate,
    public_episode_gate,
    skill_schema_gate,
)
from pokechamp.memory.evolution.journal import (
    EventJournal,
    JournalCorruptionError,
)
from pokechamp.memory.evolution.models import (
    Assignment,
    ProtectedSplitLedger,
)
from pokechamp.memory.evolution.snapshots import (
    SnapshotDiffError,
    SnapshotIntegrityError,
    SnapshotRepository,
)


def _episode(episode_id: str) -> dict:
    return {"episode_id": episode_id, "experience_index": 1}


def _skill(skill_id: str, policy: str = "Policy.") -> dict:
    return {
        "skill_id": skill_id,
        "name": skill_id,
        "policy": policy,
        "content": policy,
        "status": "active",
        "trigger": {},
    }


def _root(repository: SnapshotRepository):
    return repository.publish(
        parent_hash=None,
        experience_index=0,
        lineage_id="P0",
        assignment_id="P0",
        episodes=(),
        guides={},
        skills=(),
        audit={"schema": "test-audit"},
        require_one_episode=False,
        relationship="root",
    )


def test_snapshot_is_content_addressed_immutable_and_fails_closed_on_tamper(
    tmp_path,
):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    child = repository.publish(
        parent_hash=parent.snapshot_hash,
        experience_index=1,
        lineage_id="L1",
        assignment_id="L1-1",
        episodes=(_episode("ep-1"),),
        guides={},
        skills=(),
        audit={"update": 1},
        allowed_changes=frozenset({"episodes"}),
    )

    assert child.parent_hash == parent.snapshot_hash
    assert child.store_dir == child.path
    assert repository.open(child.snapshot_hash).episodes[0]["episode_id"] == "ep-1"
    assert repository.open(parent.snapshot_hash).episodes == ()

    member = child.path / "episodes.jsonl"
    member.chmod(0o644)
    member.write_bytes(member.read_bytes() + b"{}\n")
    with pytest.raises(SnapshotIntegrityError, match="writable|digest mismatch"):
        repository.open(child.snapshot_hash)


def test_snapshot_parent_child_allowlist_and_arm_derivation(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    with pytest.raises(SnapshotDiffError, match="outside allowlist"):
        repository.publish(
            parent_hash=parent.snapshot_hash,
            experience_index=1,
            lineage_id="L1",
            assignment_id="bad",
            episodes=(_episode("ep-1"),),
            guides={},
            skills=(_skill("s1"),),
            audit={},
            allowed_changes=frozenset({"episodes"}),
        )

    evolved = repository.publish(
        parent_hash=parent.snapshot_hash,
        experience_index=30,
        lineage_id="L1",
        assignment_id="S30-fixture",
        episodes=(_episode("ep-30"),),
        guides={"ours->opponent@gen9ou": {"guide_id": "g1"}},
        skills=(_skill("s30"),),
        audit={"fixture": True},
        allowed_changes=frozenset({"episodes", "guides", "skills"}),
        require_one_episode=False,
        relationship="derived_arm",
    )

    assert (
        repository.derive_arm_snapshot(
            parent.snapshot_hash, evolved.snapshot_hash, "M1"
        ).snapshot_hash
        == parent.snapshot_hash
    )
    assert (
        repository.derive_arm_snapshot(
            parent.snapshot_hash, evolved.snapshot_hash, "M4"
        ).snapshot_hash
        == evolved.snapshot_hash
    )
    m2 = repository.derive_arm_snapshot(
        parent.snapshot_hash, evolved.snapshot_hash, "M2"
    )
    m3 = repository.derive_arm_snapshot(
        parent.snapshot_hash, evolved.snapshot_hash, "M3"
    )
    assert m2.parent_hash == parent.snapshot_hash
    assert [row["episode_id"] for row in m2.episodes] == ["ep-30"]
    assert m2.skills == parent.skills
    assert m3.parent_hash == parent.snapshot_hash
    assert m3.episodes == parent.episodes
    assert [row["skill_id"] for row in m3.skills] == ["s30"]


def test_import_store_carries_source_audit(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "episodes.jsonl").write_text("", encoding="utf-8")
    (source / "guides.json").write_text("{}\n", encoding="utf-8")
    (source / "skills.json").write_text("[]\n", encoding="utf-8")
    audit = {"schema": "pokechamp-p0-audit-v1", "game_version": {"x": "y"}}
    (source / "audit.json").write_text(json.dumps(audit), encoding="utf-8")

    snapshot = SnapshotRepository(tmp_path / "repo").import_store(source)
    assert snapshot.audit == audit


def test_snapshot_audit_rejects_raw_model_material(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    with pytest.raises(SnapshotIntegrityError, match="unsafe raw material"):
        repository.publish(
            parent_hash=None,
            experience_index=0,
            lineage_id="P0",
            assignment_id="P0",
            episodes=(),
            guides={},
            skills=(),
            audit={"author": {"raw_response": "unvalidated text"}},
            require_one_episode=False,
            relationship="root",
        )


def test_event_journal_is_idempotent_and_hash_chained(tmp_path):
    journal = EventJournal(tmp_path / "events.jsonl")
    first = journal.append(
        "planned",
        assignment_id="a1",
        idempotency_key="a1:planned",
        payload={"value": 1},
    )
    assert (
        journal.append(
            "planned",
            assignment_id="a1",
            idempotency_key="a1:planned",
            payload={"value": 1},
        )
        == first
    )

    path = tmp_path / "events.jsonl"
    os.chmod(path, 0o644)
    path.write_bytes(path.read_bytes().replace(b'"value":1', b'"value":2'))
    with pytest.raises(JournalCorruptionError):
        journal.read()


def test_protected_ledger_accepts_frozen_schema_alias_and_sha_prefix():
    digest = "a" * 64
    ledger = ProtectedSplitLedger.from_mapping(
        {"protected_packed_sha256": [f"sha256:{digest}"]}
    )
    assignment = Assignment(
        assignment_id="a",
        lineage_id="L",
        experience_index=1,
        pairing_id="p",
        team_offset=0,
        seed=1,
        parent_hash="b" * 64,
        player_team_fingerprint=digest,
    )
    with pytest.raises(ValueError, match="protected team"):
        ledger.assert_training_assignment(assignment)


def _authoring_ledger() -> dict:
    dev_player, dev_opponent = "1" * 64, "2" * 64
    holdout_player, holdout_opponent = "3" * 64, "4" * 64

    def pairing(player, opponent):
        return "matchup:" + hashlib.sha256(f"{player}>{opponent}".encode()).hexdigest()

    dev_pair = pairing(dev_player, dev_opponent)
    holdout_pair = pairing(holdout_player, holdout_opponent)
    return {
        "schema": "pokechamp-authoring-protected-split-ledger-v1",
        "immutable": True,
        "source_protected_ledger_sha256": "a" * 64,
        "protected_pairing_ids": [dev_pair, holdout_pair],
        "protected_team_fingerprints": [
            dev_player,
            dev_opponent,
            holdout_player,
            holdout_opponent,
        ],
        "protected_manifest_hashes": ["5" * 64, "6" * 64],
        "evaluation_splits": {
            "dev": {
                "manifest_sha256": "5" * 64,
                "pairing_ids": [dev_pair],
                "player_team_fingerprints": [dev_player],
                "opponent_team_fingerprints": [dev_opponent],
            },
            "holdout": {
                "manifest_sha256": "6" * 64,
                "pairing_ids": [holdout_pair],
                "player_team_fingerprints": [holdout_player],
                "opponent_team_fingerprints": [holdout_opponent],
            },
        },
    }


def test_live_authoring_ledger_requires_complete_dev_holdout_protection():
    value = _authoring_ledger()
    ledger = ProtectedSplitLedger.from_authoring_mapping(value)
    assert ledger.source_sha256 == "a" * 64
    assert set(value["protected_team_fingerprints"]) <= set(
        ledger.protected_team_fingerprints
    )
    assert set(value["protected_pairing_ids"]) <= set(ledger.protected_pairing_ids)

    malformed = dict(value)
    malformed["schema"] = "pokechamp-protected-split-ledger-v1"
    with pytest.raises(ValueError, match="immutable authoring ledger"):
        ProtectedSplitLedger.from_authoring_mapping(malformed)

    incomplete = json.loads(json.dumps(value))
    incomplete["protected_team_fingerprints"].remove("4" * 64)
    with pytest.raises(ValueError, match="teams are not protected"):
        ProtectedSplitLedger.from_authoring_mapping(incomplete)

    invalid_source = {**value, "source_protected_ledger_sha256": "not-a-digest"}
    with pytest.raises(ValueError, match="full SHA-256"):
        ProtectedSplitLedger.from_authoring_mapping(invalid_source)


def test_live_authoring_ledger_accepts_frozen_prefixed_pairing_identity():
    value = _authoring_ledger()
    for split in ("dev", "holdout"):
        summary = value["evaluation_splits"][split]
        player = "sha256:" + summary["player_team_fingerprints"][0]
        opponent = "sha256:" + summary["opponent_team_fingerprints"][0]
        summary["player_team_fingerprints"] = [player]
        summary["opponent_team_fingerprints"] = [opponent]
        pairing = (
            "matchup:" + hashlib.sha256(f"{player}>{opponent}".encode()).hexdigest()
        )
        summary["pairing_ids"] = [pairing]
    value["protected_team_fingerprints"] = [
        "sha256:" + fingerprint for fingerprint in value["protected_team_fingerprints"]
    ]
    value["protected_pairing_ids"] = [
        value["evaluation_splits"][split]["pairing_ids"][0]
        for split in ("dev", "holdout")
    ]

    ledger = ProtectedSplitLedger.from_authoring_mapping(value)

    assert len(ledger.protected_pairing_ids) == 2
    assert all(
        not fingerprint.startswith("sha256:")
        for fingerprint in ledger.protected_team_fingerprints
    )


def test_builtin_mechanics_and_normalized_contradiction_are_fail_closed():
    mechanics = BuiltinPokemonMechanicsValidator()
    assert mechanics.validate_skill(
        {
            "policy": (
                "Rapid Spin removes entry hazards from your side; it does not "
                "remove hazards you placed on the opponent."
            ),
            "trigger": {},
        },
        {},
    ).passed
    assert not mechanics.validate_skill(
        {
            "policy": "Rapid Spin removes the opponent's hazards.",
            "trigger": {},
        },
        {},
    ).passed
    assert mechanics.validate_skill(
        {
            "policy": "Preserve the current win plan and consider switching.",
            "trigger": {},
        },
        {},
    ).passed
    assert not mechanics.validate_skill(
        {"policy": "Moonblast always wins this matchup.", "trigger": {}}, {}
    ).passed

    detector = NormalizedContradictionDetector()
    conflicts = detector.conflicts(
        {
            "policy": "Do not switch when hazards are up.",
            "trigger": {"decision_type": "normal_move"},
        },
        [
            {
                "skill_id": "switch-now",
                "status": "active",
                "policy": "Switch when hazards are up.",
                "trigger": {"decision_type": "normal_move"},
            }
        ],
    )
    assert conflicts == ["switch-now"]


def test_public_episode_gate_scans_summary_provenance_and_critic_text():
    episode = {
        "won": True,
        "public_snapshot_summary": {"safe": True},
        "provenance": {"model": "test"},
        "decision_segments": [
            {
                "public_snapshot": None,
                "next_public_snapshot": None,
                "correction": "Exploit the hidden_item from the oracle_damage.",
            }
        ],
    }
    outcome = public_episode_gate(episode, 1)
    assert not outcome.passed
    assert "forbidden" in outcome.detail


def test_skill_schema_rejects_global_wildcard_and_coercive_types():
    base = {
        "skill_id": "candidate",
        "name": "Candidate",
        "category": "combat",
        "priority": 1.0,
        "confidence": 0.5,
        "status": "candidate",
        "trigger": {},
        "policy": "Preserve the current plan.",
        "content": "Preserve the current plan.",
        "evidence_decision_ids": ["segment-1"],
    }
    assert not skill_schema_gate(base, 1).passed
    malformed = {
        **base,
        "trigger": {"decision_type": "normal_move"},
        "confidence": True,
        "evidence_decision_ids": "segment-1",
    }
    assert not skill_schema_gate(malformed, 1).passed
    assert not duplicate_gate(
        {**base, "trigger": {"decision_type": "normal_move"}},
        [{"skill_id": "candidate", "status": "retired", "policy": "Other."}],
        1,
    ).passed
