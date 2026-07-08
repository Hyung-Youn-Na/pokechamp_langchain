"""Phase B completion condition 1: deterministic episode extraction.

A fixture replayed twice produces the same episode-hash set and the same
candidate-store hash (``episode_hash`` strips ``episode_id`` / ``timestamp``
/ ``provenance``; ``episode_id`` derives from the stable team-pairing, not
the drifting Showdown ``battle_tag``). The join maps ``decisions.jsonl``
distinct ``battle_tag`` (file order) to ``battles[]`` positionally, and an
off-mode run (no telemetry) yields an empty corpus.
"""

from __future__ import annotations

import os

import pytest

from .memory_helpers import build_synthetic_run, make_decision_row, save_run

from pokechamp.memory import (
    compute_store_hash,
    episode_hash,
    join_battles_to_tags,
    load_run_artifacts,
)


def _two_battle_spec():
    # Non-eval pairings (team ids not in any realistic eval manifest here).
    return [
        (
            "battle-gen9ou-12",
            100,
            200,
            0,
            2,
            [
                (1, 0, "dragonite", "kingambit", ["kingambit"]),
                (2, 0, "dragonite", "kingambit", ["kingambit", "gholdengo"]),
            ],
        ),
        (
            "battle-gen9ou-13",
            101,
            201,
            1,
            1,
            [(1, 0, "gholdengo", "dragonite", ["dragonite"])],
        ),
    ]


def test_extract_run_deterministic_hash(tmp_path):
    run_dir = str(tmp_path / "battle_log")
    build_synthetic_run(run_dir, _two_battle_spec())
    from pokechamp.memory import extract_run

    r1 = extract_run(run_dir, out_dir=str(tmp_path / "c1"))
    r2 = extract_run(run_dir, out_dir=str(tmp_path / "c2"))

    h1 = sorted(episode_hash(e) for e in r1.episodes)
    h2 = sorted(episode_hash(e) for e in r2.episodes)
    assert h1 == h2  # identical episode-hash set
    assert [e.episode_id for e in r1.episodes] == [
        e.episode_id for e in r2.episodes
    ]  # identical episode ids (stable)
    assert compute_store_hash(str(tmp_path / "c1")) == compute_store_hash(
        str(tmp_path / "c2")
    )  # identical candidate store content
    assert len(r1.episodes) == 2
    assert r1.quarantined == []
    assert r1.n_decisions == 3


def test_join_battles_to_tags_order_matches(tmp_path):
    run_dir = str(tmp_path / "battle_log")
    build_synthetic_run(run_dir, _two_battle_spec())
    art = load_run_artifacts(run_dir)
    joined = join_battles_to_tags(art.run_json["battles"], art.decisions)
    assert len(joined) == 2
    # Tags appear in decisions.jsonl file order, matching battles[] position.
    assert joined[0][1] == "battle-gen9ou-12"
    assert joined[1][1] == "battle-gen9ou-13"
    # Per-tag row count matches the runner's memory_decisions_total aggregate.
    for _idx, _tag, battle, rows in joined:
        assert len(rows) == battle["memory"]["memory_decisions_total"]
    assert joined[0][3].__len__() == 2  # 2 decisions
    assert joined[1][3].__len__() == 1


def test_extract_off_mode_run_yields_empty(tmp_path):
    run_dir = str(tmp_path / "battle_log")
    build_synthetic_run(run_dir, _two_battle_spec())
    # An off-mode run writes no decisions.jsonl -> nothing to learn from.
    os.remove(os.path.join(run_dir, "memory", "decisions.jsonl"))
    from pokechamp.memory import extract_run

    r = extract_run(run_dir, out_dir=str(tmp_path / "c"))
    assert r.episodes == []
    assert r.n_decisions == 0
    assert r.excluded_battle_tags == []
    assert r.quarantined == []


def test_episode_id_stable_across_battle_tag_drift(tmp_path):
    # The Showdown battle_tag is a session counter that drifts run-to-run
    # (n1 -> tag1, n10 -> tags2-11, n30 -> tags12-41). episode_id must derive
    # from the stable (player_team_idx, opponent_team_idx, battle_format), so
    # two runs with the SAME team pairings but DIFFERENT tags yield the same
    # episode ids.
    spec_a = [
        (
            "battle-gen9ou-1",
            100,
            200,
            0,
            1,
            [(1, 0, "dragonite", "kingambit", ["kingambit"])],
        ),
        (
            "battle-gen9ou-2",
            101,
            201,
            1,
            1,
            [(1, 0, "gholdengo", "dragonite", ["dragonite"])],
        ),
    ]
    spec_b = [
        (
            "battle-gen9ou-99",
            100,
            200,
            0,
            1,
            [(1, 0, "dragonite", "kingambit", ["kingambit"])],
        ),
        (
            "battle-gen9ou-100",
            101,
            201,
            1,
            1,
            [(1, 0, "gholdengo", "dragonite", ["dragonite"])],
        ),
    ]
    run_a = str(tmp_path / "run_a" / "battle_log")
    run_b = str(tmp_path / "run_b" / "battle_log")
    build_synthetic_run(run_a, spec_a)
    build_synthetic_run(run_b, spec_b)
    from pokechamp.memory import extract_run

    ra = extract_run(run_a, out_dir=str(tmp_path / "ca"))
    rb = extract_run(run_b, out_dir=str(tmp_path / "cb"))
    ids_a = sorted(e.episode_id for e in ra.episodes)
    ids_b = sorted(e.episode_id for e in rb.episodes)
    assert ids_a == ids_b  # drift-immune
    # And the tags (which DO drift) are recorded but excluded from the id.
    assert {e.battle_tag for e in ra.episodes} != {e.battle_tag for e in rb.episodes}


def test_extract_run_quarantines_structural_join_mismatch(tmp_path):
    # If decisions.jsonl has a tag that has no corresponding battle (or vice
    # versa), the join is structurally ambiguous and must raise rather than
    # silently mis-map. Here battles has 2 entries but decisions has tags for
    # 3 distinct battles.
    run_dir = str(tmp_path / "battle_log")
    run_dir, run_json, rows = build_synthetic_run(run_dir, _two_battle_spec())
    rows.append(make_decision_row("battle-gen9ou-ORPHAN", 1, 0))
    save_run(run_dir, run_json, rows)
    from pokechamp.memory import extract_run

    with pytest.raises(ValueError, match="join mismatch"):
        extract_run(run_dir, out_dir=str(tmp_path / "c"))
