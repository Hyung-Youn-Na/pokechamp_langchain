from collections import Counter

import pytest

from pokechamp.memory.evolution.models import Assignment, ProtectedSplitLedger
from pokechamp.memory.splits import (
    ROLES,
    SPLITS,
    SplitFreezeError,
    TeamRecord,
    allocate_showdown_legal_splits,
    allocate_stratified_splits,
    assign_rank_quintiles,
    build_authoring_protected_ledger,
    build_protected_ledger,
    build_v3_manifest,
    canonical_json_bytes,
    pool_ledger_bytes,
    sha256_bytes,
    validate_selected_teams,
)


def _digest(value: int) -> str:
    return "sha256:" + f"{value:064x}"


def _records(count=150):
    return [
        TeamRecord(
            pool_index=index,
            path=f"team_{index}.gen9ou_team",
            file_sha256=_digest(10_000 + index),
            packed_sha256=_digest(20_000 + index),
            dynamic_score=float(index),
            dynamic_detail={"rank": index},
            packed_team=f"packed-{index}",
        )
        for index in range(count)
    ]


def test_stratified_split_is_deterministic_disjoint_and_balanced():
    records = assign_rank_quintiles(_records())
    protected = {records[0].packed_sha256, records[31].packed_sha256}
    first = allocate_stratified_splits(
        records, protected_packed_sha256=protected, seed=20260714
    )
    second = allocate_stratified_splits(
        records, protected_packed_sha256=protected, seed=20260714
    )

    first_ids = {
        split: {
            role: [record.packed_sha256 for record in first[split][role]]
            for role in ROLES
        }
        for split in SPLITS
    }
    second_ids = {
        split: {
            role: [record.packed_sha256 for record in second[split][role]]
            for role in ROLES
        }
        for split in SPLITS
    }
    assert first_ids == second_ids
    selected = [
        record for split in SPLITS for role in ROLES for record in first[split][role]
    ]
    assert len(selected) == 130
    assert len({record.packed_sha256 for record in selected}) == 130
    assert not ({record.packed_sha256 for record in selected} & protected)
    expected = {"train": 6, "dev": 1, "holdout": 6}
    for split in SPLITS:
        for role in ROLES:
            assert Counter(record.quintile for record in first[split][role]) == {
                quintile: expected[split] for quintile in range(1, 6)
            }


def test_split_fails_if_protection_exhausts_a_quintile():
    records = assign_rank_quintiles(_records())
    protected = {record.packed_sha256 for record in records if record.quintile == 1}
    with pytest.raises(SplitFreezeError, match="quintile 1"):
        allocate_stratified_splits(records, protected_packed_sha256=protected)


def test_ledgers_and_manifest_are_content_addressed():
    records = assign_rank_quintiles(_records())
    allocation = allocate_stratified_splits(records)
    pool_bytes = pool_ledger_bytes(records)
    protected = build_protected_ledger(
        [{"kind": "test", "manifest_sha256": _digest(999)}],
        [records[0].packed_sha256],
        p0_audit="synthetic",
    )
    protected_bytes = canonical_json_bytes(protected)
    manifest = build_v3_manifest(
        split="dev",
        allocation=allocation["dev"],
        battle_format="gen9ou",
        set_name="modern_replays",
        dataset_revision="v3",
        pool_size=len(records),
        pool_ledger_sha256=sha256_bytes(pool_bytes),
        protected_ledger_sha256=sha256_bytes(protected_bytes),
    )
    assert manifest["immutable"] is True
    assert manifest["n_battles"] == 5
    assert len(manifest["player"]["teams"]) == 5
    assert manifest["dataset"]["pool_ledger_sha256"] == sha256_bytes(pool_bytes)
    assert pool_bytes == pool_ledger_bytes(records)


def test_authoring_ledger_rejects_dev_holdout_teams_in_either_role():
    records = assign_rank_quintiles(_records())
    allocation = allocate_stratified_splits(records)
    prior = build_protected_ledger(
        [{"kind": "test", "manifest_sha256": _digest(999)}],
        [records[0].packed_sha256],
        p0_audit="synthetic",
    )
    prior_bytes = canonical_json_bytes(prior)

    def manifest(split):
        return build_v3_manifest(
            split=split,
            allocation=allocation[split],
            battle_format="gen9ou",
            set_name="modern_replays",
            dataset_revision="v3",
            pool_size=len(records),
            pool_ledger_sha256=_digest(10),
            protected_ledger_sha256=sha256_bytes(prior_bytes),
        )

    dev = manifest("dev")
    holdout = manifest("holdout")
    raw = build_authoring_protected_ledger(
        prior,
        {"dev": dev, "holdout": holdout},
        prior_ledger_sha256=sha256_bytes(prior_bytes),
    )
    ledger = ProtectedSplitLedger.from_mapping(raw)
    clean_player = allocation["train"]["player"][0].packed_sha256
    clean_opponent = allocation["train"]["opponent"][0].packed_sha256

    def assignment(*, player=clean_player, opponent=clean_opponent):
        return Assignment(
            assignment_id="assignment-1",
            lineage_id="lineage-1",
            experience_index=1,
            pairing_id="train-pairing",
            team_offset=0,
            seed=42,
            parent_hash=_digest(123),
            split="train",
            player_team_fingerprint=player,
            opponent_team_fingerprint=opponent,
        )

    with pytest.raises(ValueError, match="protected team fingerprint"):
        ledger.assert_training_assignment(
            assignment(player=dev["player"]["teams"][0]["packed_sha256"])
        )
    with pytest.raises(ValueError, match="protected team fingerprint"):
        ledger.assert_training_assignment(
            assignment(opponent=holdout["opponent"]["teams"][0]["packed_sha256"])
        )

    assert len(raw["protected_pairing_ids"]) == 35
    assert len(raw["evaluation_splits"]["dev"]["pairing_ids"]) == 5
    assert len(raw["evaluation_splits"]["holdout"]["pairing_ids"]) == 30
    assert (
        raw["evaluation_splits"]["dev"]["manifest_sha256"]
        in raw["protected_manifest_hashes"]
    )


def test_selected_team_validation_runs_once_per_hash_and_fails_closed(tmp_path):
    records = assign_rank_quintiles(_records())
    allocation = allocate_stratified_splits(records)
    calls = []

    def valid(packed, battle_format, showdown_dir):
        calls.append((packed, battle_format, showdown_dir))
        return True, ""

    results = validate_selected_teams(
        allocation,
        battle_format="gen9ou",
        showdown_dir=tmp_path,
        validator=valid,
    )
    assert len(results) == len(calls) == 130

    rejected = next(iter(results))

    def invalid_one(packed, battle_format, showdown_dir):
        record = next(
            record
            for split in SPLITS
            for role in ROLES
            for record in allocation[split][role]
            if record.packed_sha256 == rejected
        )
        return (False, "illegal") if packed == record.packed_team else (True, "")

    with pytest.raises(SplitFreezeError, match="Showdown rejected"):
        validate_selected_teams(
            allocation,
            battle_format="gen9ou",
            showdown_dir=tmp_path,
            validator=invalid_one,
        )

    nonfatal = validate_selected_teams(
        allocation,
        battle_format="gen9ou",
        showdown_dir=tmp_path,
        validator=invalid_one,
        fail_on_invalid=False,
    )
    assert nonfatal[rejected]["valid"] is False


def test_split_allocation_deterministically_rejects_illegal_candidates(tmp_path):
    records = assign_rank_quintiles(_records(200))
    initial = allocate_stratified_splits(records, seed=20260714)
    initially_selected = [
        record for split in SPLITS for role in ROLES for record in initial[split][role]
    ]
    rejected_packed = {
        initially_selected[0].packed_team,
        initially_selected[-1].packed_team,
    }
    calls = Counter()

    def validator(packed, battle_format, showdown_dir):
        calls[packed] += 1
        if packed in rejected_packed:
            return False, "fixture illegal"
        return True, ""

    allocation, validation, rejections, iterations = allocate_showdown_legal_splits(
        records,
        seed=20260714,
        battle_format="gen9ou",
        showdown_dir=tmp_path,
        validator=validator,
    )
    selected = [
        record
        for split in SPLITS
        for role in ROLES
        for record in allocation[split][role]
    ]

    assert iterations == 2
    assert len(selected) == len(validation) == 130
    assert all(result["valid"] is True for result in validation.values())
    assert set(rejections) == {
        initially_selected[0].packed_sha256,
        initially_selected[-1].packed_sha256,
    }
    assert not ({record.packed_team for record in selected} & rejected_packed)
    assert max(calls.values()) == 1
