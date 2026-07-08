"""Phase B / B4: eval-manifest pairings are excluded from the learning corpus.

A battle whose ``(player_team_idx, opponent_team_idx)`` pairing is fixed by the
eval manifest is never extracted (the agent must not train on the matchups it
is evaluated on). Default mode excludes the exact pairing; ``"team"`` mode
additionally excludes any matchup involving an eval team. A full eval run
(all battles are manifest pairings) yields zero extracted episodes.
"""

from __future__ import annotations

import os

from .memory_helpers import build_synthetic_run, write_eval_manifest

from pokechamp.memory import extract_run, is_eval_battle, load_eval_pairings


def test_pairing_exclusion_excludes_exact_match(tmp_path):
    # Manifest fixes (100,200) and (101,201). A run with those exact pairings
    # plus one off-manifest pairing (100,999) extracts only the off-manifest one.
    manifest = write_eval_manifest(
        str(tmp_path / "manifest.json"), [100, 101], [200, 201]
    )
    em = load_eval_pairings(manifest)
    assert is_eval_battle(100, 200, em.pairings) is True
    assert is_eval_battle(101, 201, em.pairings) is True
    # A different opponent for player 100 is NOT the fixed pairing -> included.
    assert is_eval_battle(100, 999, em.pairings) is False

    spec = [
        (
            "battle-gen9ou-A",
            100,
            200,
            0,
            1,
            [(1, 0, "dragonite", "kingambit", ["kingambit"])],
        ),
        (
            "battle-gen9ou-B",
            100,
            999,
            1,
            1,
            [(1, 0, "dragonite", "gholdengo", ["gholdengo"])],
        ),
    ]
    run_dir = str(tmp_path / "battle_log")
    build_synthetic_run(run_dir, spec)
    result = extract_run(
        run_dir, out_dir=str(tmp_path / "cand"), eval_manifest=manifest
    )
    assert len(result.episodes) == 1
    assert result.episodes[0].battle_tag == "battle-gen9ou-B"
    assert result.excluded_battle_tags == ["battle-gen9ou-A"]


def test_team_mode_excludes_any_eval_team(tmp_path):
    # Manifest fixes (100,200) only. In "team" mode, ANY battle involving
    # player 100 OR opponent 200 is excluded — even (100,999) and (555,200),
    # which are not the exact fixed pairing.
    manifest = write_eval_manifest(str(tmp_path / "manifest.json"), [100], [200])
    em = load_eval_pairings(manifest)
    assert (
        is_eval_battle(
            100,
            999,
            em.pairings,
            player_team_ids=em.player_ids,
            opp_team_ids=em.opp_ids,
            mode="team",
        )
        is True
    )
    assert (
        is_eval_battle(
            555,
            200,
            em.pairings,
            player_team_ids=em.player_ids,
            opp_team_ids=em.opp_ids,
            mode="team",
        )
        is True
    )
    # A battle with neither team in the eval sets is included.
    assert (
        is_eval_battle(
            555,
            999,
            em.pairings,
            player_team_ids=em.player_ids,
            opp_team_ids=em.opp_ids,
            mode="team",
        )
        is False
    )

    spec = [
        (
            "battle-gen9ou-A",
            100,
            999,
            0,
            1,
            [(1, 0, "dragonite", "kingambit", ["kingambit"])],
        ),
        (
            "battle-gen9ou-B",
            555,
            200,
            1,
            1,
            [(1, 0, "dragonite", "gholdengo", ["gholdengo"])],
        ),
        (
            "battle-gen9ou-C",
            555,
            999,
            1,
            1,
            [(1, 0, "gholdengo", "dragonite", ["dragonite"])],
        ),
    ]
    run_dir = str(tmp_path / "battle_log")
    build_synthetic_run(run_dir, spec)
    result = extract_run(
        run_dir,
        out_dir=str(tmp_path / "cand"),
        eval_manifest=manifest,
        exclude_mode="team",
    )
    assert len(result.episodes) == 1
    assert result.episodes[0].battle_tag == "battle-gen9ou-C"
    assert sorted(result.excluded_battle_tags) == [
        "battle-gen9ou-A",
        "battle-gen9ou-B",
    ]


def test_full_eval_run_excludes_all(tmp_path):
    # Every battle is a manifest pairing -> the whole run is held out.
    manifest = write_eval_manifest(
        str(tmp_path / "manifest.json"), [100, 101, 102], [200, 201, 202]
    )
    spec = [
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
        (
            "battle-gen9ou-3",
            102,
            202,
            0,
            1,
            [(1, 0, "kingambit", "gholdengo", ["gholdengo"])],
        ),
    ]
    run_dir = str(tmp_path / "battle_log")
    build_synthetic_run(run_dir, spec)
    result = extract_run(
        run_dir, out_dir=str(tmp_path / "cand"), eval_manifest=manifest
    )
    assert result.episodes == []
    assert len(result.excluded_battle_tags) == 3
    assert result.quarantined == []
    # Nothing written to episodes.jsonl.
    assert not os.path.exists(os.path.join(str(tmp_path / "cand"), "episodes.jsonl"))


def test_free_team_battle_is_not_excluded(tmp_path):
    # A free-team run (team_mode != fixed) has None team indices; it can never
    # match a manifest pairing, so it is never auto-excluded (best-effort).
    manifest = write_eval_manifest(str(tmp_path / "manifest.json"), [100], [200])
    em = load_eval_pairings(manifest)
    assert is_eval_battle(None, None, em.pairings) is False
    assert (
        is_eval_battle(
            None,
            None,
            em.pairings,
            player_team_ids=em.player_ids,
            opp_team_ids=em.opp_ids,
            mode="team",
        )
        is False
    )
