from __future__ import annotations

import pytest

from tests.memory_helpers import make_snapshot

from pokechamp.memory.evolution.gates import (
    AcceptingMechanicsValidator,
    BuiltinPokemonMechanicsValidator,
)
from pokechamp.memory.evolution.models import Assignment, BattleArtifact
from pokechamp.memory.evolution.postbattle import (
    ArtifactAuthor,
    PostBattleUpdater,
    StaticReplayJudge,
)
from pokechamp.memory.evolution.snapshots import SnapshotRepository


PLAYER_FP = "a" * 64
OPPONENT_FP = "b" * 64


def _root(repository: SnapshotRepository):
    return repository.publish(
        parent_hash=None,
        experience_index=0,
        lineage_id="P0",
        assignment_id="P0",
        episodes=(),
        guides={},
        skills=(),
        audit={},
        require_one_episode=False,
        relationship="root",
    )


def _parent_at(
    repository: SnapshotRepository,
    index: int,
    *,
    episodes=(),
    skills=(),
):
    root = _root(repository)
    if index == 0:
        return root
    changes = set()
    if episodes:
        changes.add("episodes")
    if skills:
        changes.add("skills")
    return repository.publish(
        parent_hash=root.snapshot_hash,
        experience_index=index,
        lineage_id="fixture",
        assignment_id=f"fixture-{index}",
        episodes=episodes,
        guides={},
        skills=skills,
        audit={},
        allowed_changes=frozenset(changes),
        require_one_episode=False,
        relationship="derived_arm",
    )


def _assignment(parent, index: int) -> Assignment:
    return Assignment(
        assignment_id=f"L1-{index}",
        lineage_id="L1",
        experience_index=index,
        pairing_id=f"pair-{index}",
        team_offset=index - 1,
        seed=42,
        parent_hash=parent.snapshot_hash,
        player_team_fingerprint=PLAYER_FP,
        opponent_team_fingerprint=OPPONENT_FP,
        manifest_path="/fixture/manifest.json",
        manifest_hash="c" * 64,
    )


def _segment(index: int = 1) -> dict:
    snapshot = make_snapshot(
        snapshot_id=f"s-{index}",
        turn=index,
        decision_index=0,
        revealed_opp_moves=("suckerpunch",),
        available_actions=("earthquake", "suckerpunch"),
        can_tera=True,
        tera_used=False,
        my_plan="preserve Dragonite",
        experience_index=index,
    )
    next_snapshot = make_snapshot(
        snapshot_id=f"s-{index}-next",
        turn=index + 1,
        decision_index=0,
        available_actions=("earthquake",),
        experience_index=index,
    )
    return {
        "segment_id": f"seg-{index}",
        "turn": index,
        "decision_index": 0,
        "matchup_key": snapshot.matchup_key,
        "public_snapshot": snapshot.to_dict(),
        "legal_action_ids": list(snapshot.available_actions),
        "proposed_action_id": "move:earthquake",
        "actual_action_id": "move:earthquake",
        "next_public_snapshot": next_snapshot.to_dict(),
        "next_snapshot_fingerprint": next_snapshot.fingerprint(),
        "battle_outcome": "win",
        "mistake": "The executed line did not preserve the current win plan.",
        "correction": "Compare every legal action against the current win plan.",
        "mistake_public_evidence": {
            "actual_action_id": "move:earthquake",
            "public_snapshot.my_plan": snapshot.my_plan,
        },
        "importance": 1.0,
    }


def _artifact(
    assignment: Assignment,
    *,
    candidate=None,
    guide=None,
    retrieved_skills=(),
    exposures=(),
) -> BattleArtifact:
    return BattleArtifact.from_mapping(
        {
            "assignment_id": assignment.assignment_id,
            "battle_tag": f"battle-{assignment.experience_index}",
            "battle_format": "gen9ou",
            "outcome": "win",
            "turns": 2,
            "decision_count": 1,
            "decision_segments": [_segment(assignment.experience_index)],
            "retrieved_skill_ids": list(retrieved_skills),
            "skill_exposures": list(exposures),
            "candidate_skill": candidate,
            "guide_candidate": guide,
            "provenance": {
                "model": "ollama/glm-5.1:cloud",
                "model_version": "glm-5.1",
                "temperature": 0.3,
                "prompt_hash": "p" * 64,
                "prompt_algo": "react",
                "public_info_mask": "test",
            },
        }
    )


def _candidate(index: int) -> dict:
    return {
        "skill_id": f"candidate-{index}",
        "name": "Conditional Sucker Punch",
        "category": "combat",
        "priority": 1.0,
        "confidence": 0.7,
        "status": "candidate",
        "trigger": {
            "decision_type": "normal_move",
            "requires_legal_actions": ["move:suckerpunch"],
        },
        "policy": (
            "Use Sucker Punch only when the target selected a damaging attack; "
            "it fails against a status move or a switch."
        ),
        "evidence_decision_ids": [f"seg-{index}"],
    }


def _helpful_verdicts():
    return [
        {
            "parse_valid": True,
            "legal": True,
            "helpful": helpful,
            "hard_harm": False,
            "action_id": "move:earthquake",
        }
        for helpful in (True, True, False)
    ]


def _probation_skill(*, exposures: int = 0, helpful: int = 0, supersedes=()) -> dict:
    return {
        "skill_id": "probation-1",
        "name": "Preserve plan",
        "status": "probation",
        "trigger": {"decision_type": "normal_move"},
        "policy": "Preserve the current win plan and consider switching.",
        "content": "Preserve the current win plan and consider switching.",
        "evidence_decision_ids": ["old-segment"],
        "gate_results": [],
        "exposure_count": exposures,
        "helpful_count": helpful,
        "hard_harm_count": 0,
        "supersedes_skill_ids": list(supersedes),
    }


def test_rich_episode_and_b3_candidate_enter_probation(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _parent_at(repository, 0)
    assignment = _assignment(parent, 1)
    candidate = _candidate(1)
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=BuiltinPokemonMechanicsValidator(),
        replay_judge=StaticReplayJudge({candidate["skill_id"]: _helpful_verdicts()}),
    )

    draft = updater.update(
        parent,
        _artifact(assignment, candidate=candidate),
        assignment,
    )

    assert len(draft.episodes) == 1
    assert len(draft.episodes[0]["decision_segments"]) == 1
    assert draft.skills[0]["status"] == "probation"
    assert [gate["gate"] for gate in draft.skills[0]["gate_results"]] == [
        "public_info",
        "schema",
        "mechanics",
        "source_trigger",
        "source_mistake",
        "duplicate",
        "contradiction",
        "replay_b3",
    ]
    attempt = draft.audit["candidate_attempts"][0]
    assert attempt["disposition"] == "probation"
    assert all("raw_response" not in row for row in attempt["replay_verdicts"])


def test_candidate_requires_exactly_one_source_state(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _parent_at(repository, 0)
    assignment = _assignment(parent, 1)
    candidate = _candidate(1)
    candidate["evidence_decision_ids"] = ["seg-1", "another-state"]
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=BuiltinPokemonMechanicsValidator(),
        replay_judge=StaticReplayJudge({}),
    )

    draft = updater.update(
        parent, _artifact(assignment, candidate=candidate), assignment
    )
    attempt = draft.audit["candidate_attempts"][0]
    assert attempt["disposition"] == "rejected"
    assert attempt["gates"][1]["gate"] == "schema"
    assert attempt["gates"][1]["passed"] is False


def test_candidate_cannot_forge_probation_counters_or_gate_history(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _parent_at(repository, 0)
    assignment = _assignment(parent, 1)
    candidate = {
        **_candidate(1),
        "exposure_count": 3,
        "helpful_count": 3,
        "hard_harm_count": 0,
        "gate_results": [{"gate": "forged", "passed": True}],
    }
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=BuiltinPokemonMechanicsValidator(),
        replay_judge=StaticReplayJudge({candidate["skill_id"]: _helpful_verdicts()}),
    )

    draft = updater.update(
        parent, _artifact(assignment, candidate=candidate), assignment
    )

    attempt = draft.audit["candidate_attempts"][0]
    assert attempt["disposition"] == "rejected"
    assert attempt["gates"][1]["gate"] == "schema"
    assert "system-owned fields" in attempt["gates"][1]["detail"]
    assert draft.skills == ()


def test_candidate_requires_authored_public_mistake_and_correction(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _parent_at(repository, 0)
    assignment = _assignment(parent, 1)
    candidate = _candidate(1)
    artifact_value = _artifact(assignment, candidate=candidate).to_dict()
    artifact_value["decision_segments"][0]["mistake"] = ""
    artifact_value["decision_segments"][0]["correction"] = ""
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=BuiltinPokemonMechanicsValidator(),
        replay_judge=StaticReplayJudge({candidate["skill_id"]: _helpful_verdicts()}),
    )

    draft = updater.update(
        parent, BattleArtifact.from_mapping(artifact_value), assignment
    )
    attempt = draft.audit["candidate_attempts"][0]
    assert attempt["disposition"] == "rejected"
    assert any(
        gate["gate"] == "source_mistake" and not gate["passed"]
        for gate in attempt["gates"]
    )


@pytest.mark.parametrize(
    "evidence",
    [
        {},
        {"actual_action_id": "move:earthquake"},
        {
            "actual_action_id": "move:protect",
            "public_snapshot.my_plan": "preserve Dragonite",
        },
        {
            "actual_action_id": "move:earthquake",
            "public_snapshot.hidden_item": "Leftovers",
        },
    ],
)
def test_candidate_source_mistake_requires_exact_public_transition_evidence(
    tmp_path, evidence
):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _parent_at(repository, 0)
    assignment = _assignment(parent, 1)
    candidate = _candidate(1)
    artifact_value = _artifact(assignment, candidate=candidate).to_dict()
    artifact_value["decision_segments"][0]["mistake_public_evidence"] = evidence
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=BuiltinPokemonMechanicsValidator(),
        replay_judge=StaticReplayJudge({candidate["skill_id"]: _helpful_verdicts()}),
    )

    draft = updater.update(
        parent, BattleArtifact.from_mapping(artifact_value), assignment
    )

    gate = next(
        gate
        for gate in draft.audit["candidate_attempts"][0]["gates"]
        if gate["gate"] in {"public_info", "source_mistake"} and gate["passed"] is False
    )
    assert gate["gate"] in {"public_info", "source_mistake"}


def test_probation_exposure_requires_public_matching_trigger_and_judge(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _parent_at(
        repository,
        1,
        skills=(_probation_skill(),),
    )
    assignment = _assignment(parent, 2)
    judge = {
        "parse_valid": True,
        "legal": True,
        "helpful": True,
        "hard_harm": False,
        "action_id": "move:earthquake",
        "raw_response": '{"helpful":true}',
        "identity": {"backend": "fake:test"},
    }
    artifact = _artifact(
        assignment,
        retrieved_skills=("probation-1",),
        exposures=(
            {
                "skill_id": "probation-1",
                "segment_id": "seg-2",
                "evaluable": True,
                "judge": judge,
            },
            {
                "skill_id": "probation-1",
                "segment_id": "unknown",
                "evaluable": True,
                "judge": judge,
            },
        ),
    )
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=BuiltinPokemonMechanicsValidator(),
        replay_judge=StaticReplayJudge({}),
    )

    draft = updater.update(parent, artifact, assignment)
    skill = draft.skills[0]
    assert skill["exposure_count"] == 1
    assert skill["helpful_count"] == 1
    dispositions = [row["disposition"] for row in draft.audit["probation_exposures"]]
    assert dispositions == ["accepted", "rejected"]
    assert {row["assignment_id"] for row in draft.audit["probation_exposures"]} == {
        assignment.assignment_id
    }
    assert "raw_response" not in draft.audit["probation_exposures"][0]["judge"]


def test_probation_exposure_rejects_coercive_boolean_verdicts(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _parent_at(repository, 1, skills=(_probation_skill(),))
    assignment = _assignment(parent, 2)
    artifact = _artifact(
        assignment,
        retrieved_skills=("probation-1",),
        exposures=(
            {
                "skill_id": "probation-1",
                "segment_id": "seg-2",
                "evaluable": True,
                "judge": {
                    "parse_valid": "true",
                    "legal": "true",
                    "helpful": "false",
                    "hard_harm": "false",
                    "action_id": "move:earthquake",
                    "raw_response": '{"parse_valid":"true"}',
                    "identity": {"backend": "fake:test"},
                },
            },
        ),
    )
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=BuiltinPokemonMechanicsValidator(),
        replay_judge=StaticReplayJudge({}),
    )

    draft = updater.update(parent, artifact, assignment)

    assert draft.skills[0]["exposure_count"] == 0
    attempt = draft.audit["probation_exposures"][0]
    assert attempt["disposition"] == "rejected"
    assert "JSON booleans" in attempt["detail"]


def test_s30_freeze_retires_insufficient_probation(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _parent_at(
        repository,
        29,
        skills=(_probation_skill(exposures=2, helpful=2),),
    )
    assignment = _assignment(parent, 30)
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=BuiltinPokemonMechanicsValidator(),
        replay_judge=StaticReplayJudge({}),
    )

    draft = updater.update(parent, _artifact(assignment), assignment)
    skill = draft.skills[0]
    assert skill["status"] == "retired"
    assert skill["gate_results"][-1]["passed"] is False
    assert "insufficient_probation_evidence" in skill["gate_results"][-1]["detail"]
    assert draft.audit["probation_freezes"] == [
        {
            "assignment_id": assignment.assignment_id,
            "experience_index": 30,
            "skill_id": "probation-1",
            "previous_status": "probation",
            "disposition": "retired",
            "reason": "insufficient_probation_evidence",
            "exposure_count": 2,
            "helpful_count": 2,
            "hard_harm_count": 0,
        }
    ]


def test_supersession_occurs_only_with_valid_s30_promotion(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    target = {
        "skill_id": "old-active",
        "name": "Old",
        "status": "active",
        "trigger": {},
        "policy": "Old policy.",
        "content": "Old policy.",
    }
    candidate = _probation_skill(exposures=3, helpful=2, supersedes=("old-active",))
    parent = _parent_at(repository, 29, skills=(target, candidate))
    assignment = _assignment(parent, 30)
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=BuiltinPokemonMechanicsValidator(),
        replay_judge=StaticReplayJudge({}),
    )

    early_repository = SnapshotRepository(tmp_path / "early-snapshots")
    early_parent = _parent_at(early_repository, 1, skills=(target, candidate))
    early_assignment = _assignment(early_parent, 2)
    early = updater.update(early_parent, _artifact(early_assignment), early_assignment)
    early_by_id = {skill["skill_id"]: skill for skill in early.skills}
    assert early_by_id["old-active"]["status"] == "active"
    assert early_by_id["probation-1"]["status"] == "probation"

    draft = updater.update(parent, _artifact(assignment), assignment)
    by_id = {skill["skill_id"]: skill for skill in draft.skills}
    assert by_id["probation-1"]["status"] == "active"
    assert by_id["old-active"]["status"] == "superseded"
    assert by_id["old-active"]["superseded_by"] == "probation-1"
    assert [row["disposition"] for row in draft.audit["probation_freezes"]] == [
        "active",
        "superseded",
    ]

    invalid = _probation_skill(exposures=3, helpful=3, supersedes=("missing-target",))
    invalid_parent = _parent_at(
        SnapshotRepository(tmp_path / "invalid-snapshots"),
        29,
        skills=(invalid,),
    )
    invalid_assignment = _assignment(invalid_parent, 30)
    invalid_draft = updater.update(
        invalid_parent, _artifact(invalid_assignment), invalid_assignment
    )
    assert invalid_draft.skills[0]["status"] == "retired"
    assert (
        "invalid_supersedes_targets"
        in invalid_draft.skills[0]["gate_results"][-1]["detail"]
    )


def test_checkpoint_guide_rejects_reverse_direction_evidence(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    current_key = _segment(10)["matchup_key"]
    old = (
        {
            "episode_id": "old-1",
            "matchup_key": current_key,
            "decision_segments": [],
        },
        {
            "episode_id": "old-2",
            "matchup_key": current_key,
            "decision_segments": [],
        },
    )
    parent = _parent_at(repository, 9, episodes=old)
    assignment = _assignment(parent, 10)
    artifact_without_guide = _artifact(assignment)
    new_episode = ArtifactAuthor().build_episode(artifact_without_guide, assignment)
    guide = {
        "guide_id": "guide-reversed",
        "matchup_key": "kingambit->dragonite@gen9ou",
        "battle_format": "gen9ou",
        "mechanic_summary": "Preserve the current win plan and consider switching.",
        "confidence": 0.7,
        "sample_size": 3,
        "source_episode_ids": ["old-1", "old-2", new_episode["episode_id"]],
        "experience_index": 10,
    }
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=AcceptingMechanicsValidator(),
        replay_judge=StaticReplayJudge({}),
    )

    draft = updater.update(
        parent,
        _artifact(assignment, guide=guide),
        assignment,
    )
    attempt = draft.audit["guide_attempts"][0]
    assert attempt["disposition"] == "rejected"
    assert any(
        gate["gate"] == "source_trigger" and not gate["passed"]
        for gate in attempt["gates"]
    )
    assert draft.guides == {}


@pytest.mark.parametrize(
    ("field", "value", "detail"),
    [
        ("battle_format", "gen8ou", "battle_format mismatch"),
        ("sample_size", 2, "sample_size"),
    ],
)
def test_checkpoint_guide_rejects_format_and_sample_mismatch(
    tmp_path, field, value, detail
):
    repository = SnapshotRepository(tmp_path / field / "snapshots")
    current_key = _segment(10)["matchup_key"]
    old = tuple(
        {
            "episode_id": f"old-{index}",
            "matchup_key": current_key,
            "decision_segments": [],
        }
        for index in (1, 2)
    )
    parent = _parent_at(repository, 9, episodes=old)
    assignment = _assignment(parent, 10)
    artifact = _artifact(assignment)
    current = ArtifactAuthor().build_episode(artifact, assignment)
    guide = {
        "guide_id": "guide-checkpoint",
        "matchup_key": current_key,
        "battle_format": "gen9ou",
        "mechanic_summary": "Preserve the current win plan and consider switching.",
        "confidence": 0.7,
        "sample_size": 3,
        "source_episode_ids": ["old-1", "old-2", current["episode_id"]],
        "experience_index": 10,
        field: value,
    }
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=AcceptingMechanicsValidator(),
        replay_judge=StaticReplayJudge({}),
    )

    draft = updater.update(
        parent,
        _artifact(assignment, guide=guide),
        assignment,
    )

    attempt = draft.audit["guide_attempts"][0]
    assert attempt["disposition"] == "rejected"
    schema = next(gate for gate in attempt["gates"] if gate["gate"] == "schema")
    assert schema["passed"] is False
    assert detail in schema["detail"]
