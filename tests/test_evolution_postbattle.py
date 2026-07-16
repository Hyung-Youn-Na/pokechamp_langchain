from __future__ import annotations

import json

import pytest

from tests.memory_helpers import make_snapshot

from pokechamp.memory.config import PREVIEW_PUBLIC_INFO_MASK
from pokechamp.memory.evolution.authoring import (
    DurableModelAuthor,
    DurableResponseStore,
    ModelIdentity,
)
from pokechamp.memory.evolution.gates import (
    AcceptingMechanicsValidator,
    BuiltinPokemonMechanicsValidator,
    duplicate_gate,
    replay_b3_gate,
    skill_schema_gate,
    source_trigger_gate,
)
from pokechamp.memory.evolution.models import (
    Assignment,
    BattleArtifact,
    GateOutcome,
    ReplayVerdict,
)
from pokechamp.memory.evolution.postbattle import (
    ArtifactAuthor,
    DIAGNOSTIC_BYPASSED_GATES,
    EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE,
    PostBattleUpdater,
    StaticReplayJudge,
)
from pokechamp.memory.evolution.snapshots import SnapshotRepository
from pokechamp.memory.keys import opponent_team_key, preview_matchup_key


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


def _segment(index: int = 1, *, experience_index: int | None = None) -> dict:
    experience = index if experience_index is None else experience_index
    snapshot = make_snapshot(
        snapshot_id=f"s-{index}",
        turn=index,
        decision_index=0,
        revealed_opp_moves=("suckerpunch",),
        available_actions=("earthquake", "suckerpunch"),
        can_tera=True,
        tera_used=False,
        my_plan="preserve Dragonite",
        experience_index=experience,
    )
    next_snapshot = make_snapshot(
        snapshot_id=f"s-{index}-next",
        turn=index + 1,
        decision_index=0,
        available_actions=("earthquake",),
        experience_index=experience,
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


def _preview_segment(index: int = 1, *, importance: float = 1.0) -> dict:
    own_species = ("glimmora", "dragapult")
    opponent_species = ("gholdengo", "samurotthisui")
    source = make_snapshot(
        snapshot_id=f"preview-{index}",
        turn=0,
        # Build a baseline dataclass first, then install the additive preview
        # fields in the durable artifact dict.  Shared model tests separately
        # own strict lead-snapshot construction and descriptor validation.
        decision_type="normal_move",
        active_species="",
        opp_species="",
        revealed_opp_species=opponent_species,
        available_actions=("lead:glimmora", "lead:dragapult"),
        experience_index=index,
    ).to_dict()
    # These additive v2 fields are the typed, pre-decision roster contract.
    # Keeping the fixture as a dict lets the evolution test focus on the
    # durable artifact while the shared model tests own round-trip validation.
    source.update(
        {
            "decision_type": "lead",
            "preview_own_species": list(own_species),
            "preview_opponent_species": list(opponent_species),
            "preview_own_team": [
                {
                    "species": species,
                    "types": [],
                    "ability": None,
                    "item": None,
                    "moves": [],
                    "base_stats": {},
                }
                for species in own_species
            ],
            "preview_opponent_team": [
                {
                    "species": species,
                    "types": [],
                    "possible_abilities": [],
                    "base_stats": {},
                }
                for species in opponent_species
            ],
            "matchup_key": preview_matchup_key(own_species, opponent_species, "gen9ou"),
            "opponent_team_key": opponent_team_key(opponent_species, "gen9ou"),
            "public_info_mask": PREVIEW_PUBLIC_INFO_MASK,
        }
    )
    next_snapshot = make_snapshot(
        snapshot_id=f"preview-{index}-next",
        turn=1,
        active_species="glimmora",
        opp_species="samurott-hisui",
        revealed_opp_species=("samurott-hisui", "gholdengo"),
        available_actions=("earthpower",),
        experience_index=index,
    )
    return {
        "segment_id": f"preview-seg-{index}",
        "turn": 0,
        "decision_index": 0,
        "matchup_key": source["matchup_key"],
        "public_snapshot": source,
        "legal_action_ids": ["lead:dragapult", "lead:glimmora"],
        "proposed_action_id": "lead:glimmora",
        "actual_action_id": "lead:glimmora",
        "next_public_snapshot": next_snapshot.to_dict(),
        "next_snapshot_fingerprint": next_snapshot.fingerprint(),
        "battle_outcome": "win",
        "mistake": "The lead exposed the plan to the visible opposing roster.",
        "correction": "Choose a lead from only the two public rosters.",
        "mistake_public_evidence": {
            "actual_action_id": "lead:glimmora",
            "public_snapshot.preview_opponent_species": source[
                "preview_opponent_species"
            ],
        },
        "importance": importance,
    }


def _lead_candidate(index: int = 1) -> dict:
    return {
        "skill_id": f"lead-candidate-{index}",
        "name": "Preview roster lead",
        "category": "lead",
        "priority": 1.0,
        "confidence": 0.7,
        "status": "candidate",
        "trigger": {
            "decision_type": "lead",
            "requires_own_team_species": ["glimmora"],
            "requires_opponent_team_species": ["gholdengo"],
        },
        "policy": (
            "At team preview, choose a legal lead using only the two visible "
            "rosters and preserve the stated win path."
        ),
        "content": (
            "At team preview, choose a legal lead using only the two visible "
            "rosters and preserve the stated win path."
        ),
        "evidence_decision_ids": [f"preview-seg-{index}"],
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


def test_diagnostic_force_active_bypasses_efficacy_gates_but_audits_them(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    candidate = _candidate(2)
    existing = {
        "skill_id": "existing-duplicate",
        "name": "Existing duplicate",
        "category": "combat",
        "status": "active",
        "trigger": dict(candidate["trigger"]),
        "policy": candidate["policy"],
        "content": candidate["policy"],
        "evidence_decision_ids": ["old-segment"],
    }
    parent = _parent_at(repository, 1, skills=(existing,))
    assignment = _assignment(parent, 2)
    artifact_value = _artifact(assignment, candidate=candidate).to_dict()
    segment = dict(artifact_value["decision_segments"][0])
    segment.update(
        {
            "mistake": "",
            "correction": "",
            "mistake_public_evidence": {},
        }
    )
    artifact_value["decision_segments"] = [segment]
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=BuiltinPokemonMechanicsValidator(),
        replay_judge=StaticReplayJudge({}),
        max_lineage_candidates=30,
        evolution_policy=EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE,
    )

    draft = updater.update(
        parent,
        BattleArtifact.from_mapping(artifact_value),
        assignment,
    )

    evolved = next(
        skill for skill in draft.skills if skill["skill_id"] == "candidate-2"
    )
    assert evolved["status"] == "active"
    assert draft.candidate_disposition == "forced_active"
    attempt = draft.audit["candidate_attempts"][0]
    gates = {gate["gate"]: gate for gate in attempt["gates"]}
    assert gates["source_mistake"]["passed"] is False
    assert gates["duplicate"]["passed"] is False
    assert gates["diagnostic_force_active"]["passed"] is True
    assert "replay_b3" not in gates
    assert attempt["replay_verdicts"] == []
    assert attempt["bypassed_gates"] == list(DIAGNOSTIC_BYPASSED_GATES)
    assert attempt["hard_gate_count"] == 5
    assert draft.audit["evolution_policy"] == (EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE)
    child = repository.publish(
        parent_hash=parent.snapshot_hash,
        experience_index=assignment.experience_index,
        lineage_id=assignment.lineage_id,
        assignment_id=assignment.assignment_id,
        episodes=draft.episodes,
        guides=draft.guides,
        skills=draft.skills,
        audit=draft.audit,
        allowed_changes=draft.changed_layers,
        require_one_episode=True,
        relationship="lineage_child",
    )
    assert any(
        skill["skill_id"] == "candidate-2" and skill["status"] == "active"
        for skill in child.skills
    )


def test_force_active_retry_feedback_can_be_restored_after_restart():
    class RecordingAuthor:
        def __init__(self):
            self.feedback = []

        def record_diagnostic_rejection(self, feedback):
            self.feedback.append(feedback)

    author = RecordingAuthor()
    updater = PostBattleUpdater(
        author=author,
        mechanics=BuiltinPokemonMechanicsValidator(),
        replay_judge=StaticReplayJudge({}),
        evolution_policy=EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE,
    )

    updater.restore_postrun_failure(
        "diagnostic hard admission gate failed: schema: missing policy"
    )
    updater.restore_postrun_failure(
        "candidate normalization: diagnostic trigger aliases conflict"
    )
    updater.restore_postrun_failure("temporary transport failure")

    assert author.feedback == [
        "schema: missing policy",
        "candidate normalization: diagnostic trigger aliases conflict",
    ]


def test_diagnostic_force_active_audits_but_bypasses_mechanics_failure(tmp_path):
    class RejectingSkillMechanics(AcceptingMechanicsValidator):
        def validate_skill(self, candidate, evidence):
            return GateOutcome("mechanics", False, "fixture rejection")

    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _parent_at(repository, 0)
    assignment = _assignment(parent, 1)
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=RejectingSkillMechanics(),
        replay_judge=StaticReplayJudge({}),
        evolution_policy=EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE,
    )

    draft = updater.update(
        parent,
        _artifact(assignment, candidate=_candidate(1)),
        assignment,
    )

    assert draft.candidate_disposition == "forced_active"
    attempt = draft.audit["candidate_attempts"][0]
    mechanics = next(gate for gate in attempt["gates"] if gate["gate"] == "mechanics")
    assert mechanics == {
        "gate": "mechanics",
        "passed": False,
        "detail": "fixture rejection",
        "evidence_ids": [],
        "experience_index": 1,
    }
    assert "mechanics" in attempt["bypassed_gates"]


def test_diagnostic_force_active_records_episode_mechanics_failure_as_advisory(
    tmp_path,
):
    class RejectingEpisodeMechanics(AcceptingMechanicsValidator):
        def validate_episode(self, episode):
            return GateOutcome("mechanics", False, "fixture episode rejection")

    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _parent_at(repository, 0)
    assignment = _assignment(parent, 1)
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=RejectingEpisodeMechanics(),
        replay_judge=StaticReplayJudge({}),
        evolution_policy=EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE,
    )

    draft = updater.update(
        parent,
        _artifact(assignment, candidate=_candidate(1)),
        assignment,
    )

    episode_gates = draft.audit["postbattle_updates"][0]["episode_gates"]
    assert episode_gates == [
        {
            "gate": "public_info",
            "passed": True,
            "detail": "",
            "evidence_ids": [],
            "experience_index": 1,
        },
        {
            "gate": "schema",
            "passed": True,
            "detail": "",
            "evidence_ids": [],
            "experience_index": 1,
        },
        {
            "gate": "mechanics",
            "passed": False,
            "detail": "fixture episode rejection",
            "evidence_ids": [],
            "experience_index": 1,
        },
    ]
    assert draft.candidate_disposition == "forced_active"


def test_gated_mode_rejects_episode_mechanics_failure(tmp_path):
    class RejectingEpisodeMechanics(AcceptingMechanicsValidator):
        def validate_episode(self, episode):
            return GateOutcome("mechanics", False, "fixture episode rejection")

    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _parent_at(repository, 0)
    assignment = _assignment(parent, 1)
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=RejectingEpisodeMechanics(),
        replay_judge=StaticReplayJudge({}),
    )

    with pytest.raises(
        ValueError,
        match="mechanics gate failed: fixture episode rejection",
    ):
        updater.update(
            parent,
            _artifact(assignment, candidate=_candidate(1)),
            assignment,
        )


def test_diagnostic_force_active_rejects_skill_id_collision(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    candidate = _candidate(2)
    parent = _parent_at(
        repository,
        1,
        skills=(
            {
                "skill_id": candidate["skill_id"],
                "status": "active",
                "trigger": {"decision_type": "normal_move"},
                "policy": "An older distinct policy.",
            },
        ),
    )
    assignment = _assignment(parent, 2)
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=BuiltinPokemonMechanicsValidator(),
        replay_judge=StaticReplayJudge({}),
        evolution_policy=EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE,
    )

    with pytest.raises(ValueError, match="hard admission gate failed: skill_id_unique"):
        updater.update(
            parent,
            _artifact(assignment, candidate=candidate),
            assignment,
        )


def test_diagnostic_force_active_rejects_missing_required_candidate(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _parent_at(repository, 0)
    assignment = _assignment(parent, 1)
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=BuiltinPokemonMechanicsValidator(),
        replay_judge=StaticReplayJudge({}),
        evolution_policy=EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE,
    )

    with pytest.raises(ValueError, match="produced no candidate"):
        updater.update(parent, _artifact(assignment, candidate=None), assignment)


def test_episode_reserves_exactly_one_preview_slot_and_keeps_combat_identity():
    parent = type("Parent", (), {"snapshot_hash": "a" * 64})()
    assignment = _assignment(parent, 1)
    first_combat = _segment(1)
    first_combat["importance"] = 0.1
    later_a = _segment(2)
    later_a["segment_id"] = "combat-high-a"
    later_a["importance"] = 9.0
    later_b = _segment(3)
    later_b["segment_id"] = "combat-high-b"
    later_b["importance"] = 8.0
    artifact = BattleArtifact.from_mapping(
        {
            **_artifact(assignment).to_dict(),
            "decision_count": 5,
            "decision_segments": [
                _preview_segment(1, importance=1.0),
                {**_preview_segment(1, importance=10.0), "segment_id": "preview-best"},
                first_combat,
                later_a,
                later_b,
            ],
        }
    )

    episode = ArtifactAuthor().build_episode(artifact, assignment)

    retained_ids = [row["segment_id"] for row in episode["decision_segments"]]
    assert retained_ids == ["preview-best", "combat-high-a", "combat-high-b"]
    assert (
        sum(
            row["public_snapshot"]["decision_type"] == "lead"
            for row in episode["decision_segments"]
        )
        == 1
    )
    assert episode["matchup_key"] == first_combat["public_snapshot"]["matchup_key"]
    assert (
        episode["opponent_team_key"]
        == first_combat["public_snapshot"]["opponent_team_key"]
    )


def test_artifact_author_reserves_embedded_candidate_source_with_preview(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _parent_at(repository, 0)
    assignment = _assignment(parent, 1)
    candidate = _candidate(10)
    artifact = BattleArtifact.from_mapping(
        {
            **_artifact(assignment, candidate=candidate).to_dict(),
            "decision_count": 4,
            "decision_segments": [
                _preview_segment(1),
                _segment(1, experience_index=1),
                _segment(2, experience_index=1),
                _segment(10, experience_index=1),
            ],
        }
    )
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=BuiltinPokemonMechanicsValidator(),
        replay_judge=StaticReplayJudge({}),
        evolution_policy=EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE,
    )

    draft = updater.update(parent, artifact, assignment)

    retained_ids = [
        segment["segment_id"] for segment in draft.episodes[0]["decision_segments"]
    ]
    assert retained_ids == ["preview-seg-1", "seg-1", "seg-10"]
    source_gate = next(
        gate
        for gate in draft.audit["candidate_attempts"][0]["gates"]
        if gate["gate"] == "source_trigger"
    )
    assert source_gate["passed"] is True
    assert source_gate["evidence_ids"] == ["seg-10"]


def test_force_active_cited_late_segment_is_persisted_with_preview(tmp_path):
    class CapturingModel:
        def __init__(self, response):
            self.response = response
            self.prompts = []

        def invoke_json(self, system_prompt, user_prompt):
            self.prompts.append((system_prompt, user_prompt))
            return self.response

    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _parent_at(repository, 0)
    assignment = _assignment(parent, 1)
    artifact = BattleArtifact.from_mapping(
        {
            **_artifact(assignment).to_dict(),
            "decision_count": 4,
            "decision_segments": [
                _preview_segment(1),
                _segment(1, experience_index=1),
                _segment(2, experience_index=1),
                _segment(10, experience_index=1),
            ],
            "gameplay_knowledge_context": {
                "schema": "pokechamp-author-gameplay-knowledge-v1",
                "battle_tag": "battle-1",
                "decision_traces": [
                    {
                        "segment_id": "seg-10",
                        "prompt_checkpoints": [
                            {
                                "position": "first",
                                "user_prompt": "Public battle state and tools.",
                            }
                        ],
                        "tool_resolutions": [],
                    }
                ],
            },
        }
    )
    response = {
        "segment_annotations": [
            {
                "segment_id": "seg-10",
                "mistake": "",
                "correction": "",
                "public_evidence_paths": [],
                "importance": 1.0,
            }
        ],
        "candidate_skill": {
            "name": "Compare the late decision",
            "category": "combat",
            "priority": 1.0,
            "confidence": 0.8,
            "status": "candidate",
            "trigger": {"decision_type": "normal_move"},
            "policy": (
                "At a normal move decision, compare every legal action against "
                "the current public win plan before acting."
            ),
            "evidence_decision_ids": ["seg-10"],
            "supersedes_skill_ids": [],
        },
    }
    identity = ModelIdentity(
        backend="ollama:glm-5.2:cloud",
        model_version="glm-5.2",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    model = CapturingModel(json.dumps(response))
    author = DurableModelAuthor(
        model=model,
        identity=identity,
        response_store=DurableResponseStore(tmp_path / "responses", identity),
        require_skill_candidate=True,
        allow_cross_backbone=True,
    )
    updater = PostBattleUpdater(
        author=author,
        mechanics=BuiltinPokemonMechanicsValidator(),
        replay_judge=StaticReplayJudge({}),
        evolution_policy=EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE,
    )

    draft = updater.update(parent, artifact, assignment)

    retained_ids = [
        segment["segment_id"] for segment in draft.episodes[0]["decision_segments"]
    ]
    assert retained_ids == ["preview-seg-1", "seg-1", "seg-10"]
    assert len(retained_ids) == 3
    assert (
        sum(
            segment["public_snapshot"]["decision_type"] == "lead"
            for segment in draft.episodes[0]["decision_segments"]
        )
        == 1
    )
    assert "seg-2" not in retained_ids
    assert draft.candidate_disposition == "forced_active"

    attempt = draft.audit["candidate_attempts"][0]
    gates = {gate["gate"]: gate for gate in attempt["gates"]}
    assert gates["source_trigger"]["passed"] is True
    assert gates["source_trigger"]["evidence_ids"] == ["seg-10"]
    active_skill = next(
        skill for skill in draft.skills if skill["skill_id"] == "forced-L1-1"
    )
    assert active_skill["evidence_decision_ids"] == ["seg-10"]

    child = repository.publish(
        parent_hash=parent.snapshot_hash,
        experience_index=assignment.experience_index,
        lineage_id=assignment.lineage_id,
        assignment_id=assignment.assignment_id,
        episodes=draft.episodes,
        guides=draft.guides,
        skills=draft.skills,
        audit=draft.audit,
        allowed_changes=draft.changed_layers,
        require_one_episode=True,
        relationship="lineage_child",
    )
    persisted = repository.open(child.snapshot_hash)
    persisted_skill = next(
        skill for skill in persisted.skills if skill["skill_id"] == "forced-L1-1"
    )
    persisted_ids = {
        segment["segment_id"]
        for episode in persisted.episodes
        for segment in episode["decision_segments"]
    }
    gate_ids = set(gates["source_trigger"]["evidence_ids"])
    skill_ids = set(persisted_skill["evidence_decision_ids"])
    assert gate_ids == skill_ids
    assert skill_ids <= persisted_ids

    request = json.loads(model.prompts[0][1])
    assert {
        segment["segment_id"] for segment in request["battle"]["decision_segments"]
    } == {"preview-seg-1", "seg-1", "seg-2", "seg-10"}


def test_lead_candidate_requires_lead_category_and_roster_condition():
    candidate = _lead_candidate()
    candidate.update(
        {
            "usage_count": 0,
            "last_used_turn": -1,
            "created_experience_index": 1,
            "updated_experience_index": 1,
            "exposure_count": 0,
            "helpful_count": 0,
            "hard_harm_count": 0,
            "superseded_by": None,
        }
    )
    assert skill_schema_gate(candidate, 1).passed is True

    wrong_category = {**candidate, "category": "general"}
    gate = skill_schema_gate(wrong_category, 1)
    assert gate.passed is False
    assert "must agree" in gate.detail

    no_roster = {
        **candidate,
        "trigger": {"decision_type": "lead"},
    }
    gate = skill_schema_gate(no_roster, 1)
    assert gate.passed is False
    assert "roster condition" in gate.detail

    hindsight_policy = {
        **candidate,
        "policy": "Use the actual opponent lead and battle outcome.",
        "content": "Use the actual opponent lead and battle outcome.",
    }
    gate = skill_schema_gate(hindsight_policy, 1)
    assert gate.passed is False
    assert "post-decision information" in gate.detail


def test_lead_candidate_rejects_schema_and_source_type_bypasses():
    candidate = _lead_candidate()
    candidate.update(
        {
            "usage_count": 0,
            "last_used_turn": -1,
            "created_experience_index": 1,
            "updated_experience_index": 1,
            "exposure_count": 0,
            "helpful_count": 0,
            "hard_harm_count": 0,
            "superseded_by": None,
        }
    )

    unknown_trigger = {
        **candidate,
        "trigger": {
            **candidate["trigger"],
            "opponent_lead_species": "samurotthisui",
        },
    }
    gate = skill_schema_gate(unknown_trigger, 1)
    assert gate.passed is False
    assert "unknown trigger fields" in gate.detail

    unknown_candidate = {**candidate, "battle_outcome": "win"}
    gate = skill_schema_gate(unknown_candidate, 1)
    assert gate.passed is False
    assert "unknown candidate fields" in gate.detail

    lifecycle_forgery = {**candidate, "usage_count": 999}
    gate = skill_schema_gate(lifecycle_forgery, 1)
    assert gate.passed is False
    assert "usage_count" in gate.detail

    hindsight_alias = {**candidate, "content": "Choose the lead because we won."}
    gate = skill_schema_gate(hindsight_alias, 1)
    assert gate.passed is False
    assert "policy and content" in gate.detail

    segment = _preview_segment()
    general_bypass = {
        **candidate,
        "category": "general",
        "trigger": {"min_turn": 0},
    }
    gate = source_trigger_gate(general_bypass, {segment["segment_id"]: segment}, 1)
    assert gate.passed is False
    assert "decision type" in gate.detail


def test_roster_trigger_duplicate_jaccard_uses_canonical_species():
    policy = (
        "At team preview choose a legal lead from the visible rosters and "
        "preserve the stated win path."
    )
    candidate = {
        "skill_id": "candidate-lead",
        "trigger": {
            "decision_type": "lead",
            "requires_own_team_species": ["Great Tusk"],
        },
        "policy": policy,
    }
    existing = {
        "skill_id": "existing-lead",
        "status": "active",
        "trigger": {
            "decision_type": "lead",
            "requires_own_team_species": ["greattusk"],
        },
        "policy": policy + " Carefully.",
    }

    gate = duplicate_gate(candidate, [existing], 1)

    assert gate.passed is False
    assert "Jaccard duplicate" in gate.detail


def test_lead_candidate_passes_full_postbattle_gates_and_enters_probation(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _parent_at(repository, 0)
    assignment = _assignment(parent, 1)
    candidate = _lead_candidate()
    segment = _preview_segment()
    artifact = BattleArtifact.from_mapping(
        {
            **_artifact(assignment).to_dict(),
            "decision_count": 1,
            "decision_segments": [segment],
            "candidate_skill": candidate,
        }
    )
    updater = PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=BuiltinPokemonMechanicsValidator(),
        replay_judge=StaticReplayJudge(
            {
                candidate["skill_id"]: [
                    {
                        "parse_valid": True,
                        "legal": True,
                        "helpful": helpful,
                        "hard_harm": False,
                        "action_id": "lead:glimmora",
                    }
                    for helpful in (True, True, False)
                ]
            }
        ),
    )

    draft = updater.update(parent, artifact, assignment)

    assert draft.candidate_disposition == "probation"
    assert draft.skills[-1]["category"] == "lead"
    assert draft.skills[-1]["status"] == "probation"
    assert draft.episodes[-1]["decision_segments"][0]["actual_action_id"] == (
        "lead:glimmora"
    )


def test_b3_judge_receives_source_state_only():
    class CapturingJudge:
        def __init__(self):
            self.evidence = []

        def evaluate(self, candidate, evidence, replicate):
            self.evidence.append(evidence)
            return ReplayVerdict(
                parse_valid=True,
                legal=True,
                helpful=replicate < 2,
                hard_harm=False,
                action_id="lead:glimmora",
            )

    segment = _preview_segment()
    judge = CapturingJudge()
    outcome, _verdicts = replay_b3_gate(
        _lead_candidate(), {segment["segment_id"]: segment}, judge, 1
    )

    assert outcome.passed is True
    assert len(judge.evidence) == 3
    for evidence in judge.evidence:
        assert set(evidence[segment["segment_id"]]) == {
            "segment_id",
            "public_snapshot",
            "legal_action_ids",
        }
        serialized = str(evidence)
        assert "next_public_snapshot" not in serialized
        assert "battle_outcome" not in serialized
        assert "actual_action_id" not in serialized
        assert "proposed_action_id" not in serialized
        assert "mistake" not in serialized
        assert "correction" not in serialized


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
        "usage_count": 999,
        "last_used_turn": 999,
        "exposure_count": 3,
        "helpful_count": 3,
        "hard_harm_count": 0,
        "gate_results": [{"gate": "forged", "passed": True}],
        "superseded_by": "forged-skill",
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
