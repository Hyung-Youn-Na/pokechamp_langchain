"""Phase B completion condition 2: oracle-only values never reach episodes.jsonl.

A per-decision snapshot carrying a forbidden field (``won`` / ``rating`` /
``oracle_*``), including a nested field, is caught by the read contract on extraction
(``assert_snapshot_no_oracle`` → ``BattleMemorySnapshot.from_dict`` →
``assert_no_oracle_fields``). The offending battle is routed to
``quarantine.jsonl`` with a reason; ``episodes.jsonl`` stays clean. A clean
run extracts every battle.
"""

from __future__ import annotations

import os

from .memory_helpers import build_synthetic_run, save_run

from pokechamp.memory import EpisodeStore, OracleLeakError, extract_run


def _clean_spec(tag="battle-gen9ou-12", pidx=100, oidx=200, won=0):
    return [
        (
            tag,
            pidx,
            oidx,
            won,
            1,
            [(1, 0, "dragonite", "kingambit", ["kingambit"])],
        )
    ]


def test_oracle_field_in_snapshot_quarantined(tmp_path):
    # A clean battle plus a battle whose snapshot leaked the post-battle
    # ``won`` field at decision time. The leak battle is quarantined; the
    # clean one is extracted.
    spec = [
        (
            "battle-gen9ou-clean",
            100,
            200,
            0,
            1,
            [(1, 0, "dragonite", "kingambit", ["kingambit"])],
        ),
        (
            "battle-gen9ou-leak",
            101,
            201,
            1,
            1,
            [(1, 0, "gholdengo", "dragonite", ["dragonite"])],
        ),
    ]
    run_dir = str(tmp_path / "battle_log")
    _run_dir, run_json, rows = build_synthetic_run(run_dir, spec)
    # Taint the leak battle's snapshot with a forbidden field.
    for r in rows:
        if r["battle_tag"] == "battle-gen9ou-leak":
            r["snapshot"] = {**r["snapshot"], "won": True}
    save_run(run_dir, run_json, rows)

    result = extract_run(run_dir, out_dir=str(tmp_path / "cand"))
    assert len(result.episodes) == 1
    assert result.episodes[0].battle_tag == "battle-gen9ou-clean"
    assert len(result.quarantined) == 1
    assert result.quarantined[0]["battle_tag"] == "battle-gen9ou-leak"
    assert "oracle_leak" in result.quarantined[0]["reason"]
    # episodes.jsonl holds only the clean episode.
    eps = EpisodeStore(os.path.join(str(tmp_path / "cand"), "episodes.jsonl")).all()
    assert [e.battle_tag for e in eps] == ["battle-gen9ou-clean"]


def test_oracle_prefixed_key_quarantined(tmp_path):
    # An ``oracle_*``-prefixed key (e.g. an oracle-worker output accidentally
    # merged into the public snapshot) is rejected just like a forbidden field.
    spec = _clean_spec(tag="battle-gen9ou-oracle", pidx=300, oidx=400, won=1)
    run_dir = str(tmp_path / "battle_log")
    _run_dir, run_json, rows = build_synthetic_run(run_dir, spec)
    rows[0]["snapshot"] = {**rows[0]["snapshot"], "oracle_damage_range": [10, 20]}
    save_run(run_dir, run_json, rows)

    result = extract_run(run_dir, out_dir=str(tmp_path / "cand"))
    assert result.episodes == []
    assert len(result.quarantined) == 1
    assert "oracle_leak" in result.quarantined[0]["reason"]
    assert not os.path.exists(os.path.join(str(tmp_path / "cand"), "episodes.jsonl"))


def test_clean_episode_passes(tmp_path):
    run_dir = str(tmp_path / "battle_log")
    build_synthetic_run(run_dir, _clean_spec())
    result = extract_run(run_dir, out_dir=str(tmp_path / "cand"))
    assert len(result.episodes) == 1
    assert result.quarantined == []
    # The extracted episode's own ``won`` is a legitimate outcome field, not a
    # leak — the summary scan must not flag it.
    assert result.episodes[0].public_snapshot_summary == {
        "final_active": "dragonite",
        "opp_revealed_species": ["kingambit"],
    }


def test_assert_snapshot_no_oracle_raises_directly():
    # The gate is also exposed for direct unit use.
    from pokechamp.memory import assert_snapshot_no_oracle
    from .memory_helpers import make_snapshot

    clean = make_snapshot().to_dict()
    assert_snapshot_no_oracle(clean)  # no raise
    assert_snapshot_no_oracle(None)  # stale row passes (None handled upstream)
    leaky = {**clean, "rating": 1500}
    try:
        assert_snapshot_no_oracle(leaky)
        raise AssertionError("expected OracleLeakError")
    except OracleLeakError:
        pass

    nested_leak = {**clean, "extra": {"oracle_damage": 42}}
    try:
        assert_snapshot_no_oracle(nested_leak)
        raise AssertionError("expected nested OracleLeakError")
    except OracleLeakError:
        pass
