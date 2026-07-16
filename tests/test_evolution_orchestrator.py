from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tests.memory_helpers import make_snapshot

from pokechamp.memory.models import SkillTrigger
from pokechamp.memory.evolution.authoring import (
    AuthoringError,
    DurableModelAuthor,
    DurableModelReplayJudge,
    DurableResponseStore,
    ModelIdentity,
    _parse_single_fenced_json_object,
)
from pokechamp.memory.evolution.gates import (
    AcceptingMechanicsValidator,
    BuiltinPokemonMechanicsValidator,
)
from pokechamp.memory.evolution.models import (
    Assignment,
    BattleArtifact,
    ProtectedSplitLedger,
)
from pokechamp.memory.evolution.orchestrator import (
    EvolutionOrchestrator,
    FatalAssignmentError,
    PostrunExhaustedError,
)
from pokechamp.memory.evolution.postbattle import (
    ArtifactAuthor,
    EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE,
    PostBattleUpdater,
    StaticReplayJudge,
)
from pokechamp.memory.evolution.runner import (
    BattleStartedWithoutResultError,
    PreActionTransportError,
)
from pokechamp.memory.evolution.snapshots import SnapshotRepository


PLAYER_FP = "a" * 64
OPPONENT_FP = "b" * 64
LEDGER_HASH = "d" * 64


def _write_manifest(
    path,
    *,
    split="train",
    player_fp=PLAYER_FP,
    schema="pokechamp-fixed-team-manifest-v3",
):
    value = {
        "schema": schema,
        "immutable": True,
        "split": split,
        "protected_ledger_sha256": f"sha256:{LEDGER_HASH}",
        "player": {"teams": [{"packed_sha256": f"sha256:{player_fp}"}]},
        "opponent": {"teams": [{"packed_sha256": f"sha256:{OPPONENT_FP}"}]},
    }
    raw = json.dumps(value, sort_keys=True).encode()
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def _root(repository):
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


def _assignment(parent, manifest, manifest_hash):
    return Assignment(
        assignment_id="L1-1",
        lineage_id="L1",
        experience_index=1,
        pairing_id="pair-1",
        team_offset=0,
        seed=42,
        parent_hash=parent.snapshot_hash,
        player_team_fingerprint=PLAYER_FP,
        opponent_team_fingerprint=OPPONENT_FP,
        manifest_path=str(manifest),
        manifest_hash=manifest_hash,
    )


def _artifact(assignment):
    snapshot = make_snapshot(
        snapshot_id="source",
        available_actions=("earthquake",),
        experience_index=1,
    )
    next_snapshot = make_snapshot(
        snapshot_id="next",
        turn=6,
        available_actions=("earthquake",),
        experience_index=1,
    )
    return BattleArtifact.from_mapping(
        {
            "assignment_id": assignment.assignment_id,
            "battle_tag": "battle-1",
            "battle_format": "gen9ou",
            "outcome": "win",
            "turns": 6,
            "decision_count": 1,
            "decision_segments": [
                {
                    "segment_id": "seg-1",
                    "turn": 5,
                    "decision_index": 0,
                    "matchup_key": snapshot.matchup_key,
                    "public_snapshot": snapshot.to_dict(),
                    "legal_action_ids": list(snapshot.available_actions),
                    "proposed_action_id": "move:earthquake",
                    "actual_action_id": "move:earthquake",
                    "next_public_snapshot": next_snapshot.to_dict(),
                    "next_snapshot_fingerprint": next_snapshot.fingerprint(),
                    "battle_outcome": "win",
                    "importance": 1,
                }
            ],
            "gameplay_knowledge_context": {
                "schema": "pokechamp-author-gameplay-knowledge-v1",
                "battle_tag": "battle-1",
                "decision_traces": [
                    {
                        "segment_id": "seg-1",
                        "prompt_checkpoints": [
                            {
                                "position": "first",
                                "user_prompt": "Public battle state and tools.",
                            }
                        ],
                        "tool_resolutions": [
                            {
                                "tool_call": {
                                    "id": "tool-1",
                                    "tool": "calculate_damage",
                                    "args": {"move_name": "earthquake"},
                                },
                                "tool_result": '{"damage":42}',
                                "disposition": "executed",
                                "counts_toward_budget": True,
                            }
                        ],
                    }
                ],
            },
            "provenance": {
                "model": "ollama/glm-5.1:cloud",
                "model_version": "glm-5.1",
                "temperature": 0.3,
                "prompt_hash": "p" * 64,
                "prompt_algo": "react",
            },
        }
    )


class ReturningRunner:
    def __init__(self, artifact):
        self.artifact = artifact
        self.calls = 0

    def run(self, assignment, paths):
        self.calls += 1
        return self.artifact


class CountingUpdater:
    def __init__(self, delegate):
        self.delegate = delegate
        self.calls = 0

    def set_postrun_attempt(self, attempt):
        setter = getattr(self.delegate, "set_postrun_attempt", None)
        if callable(setter):
            setter(attempt)

    def update(self, parent, artifact, assignment):
        self.calls += 1
        return self.delegate.update(parent, artifact, assignment)


class RetryRunner(ReturningRunner):
    def run(self, assignment, paths):
        self.calls += 1
        if self.calls <= 2:
            raise PreActionTransportError("connect failed")
        return self.artifact


class ThreeFailureRunner(ReturningRunner):
    def run(self, assignment, paths):
        self.calls += 1
        if self.calls <= 3:
            raise PreActionTransportError("connect failed")
        return self.artifact


class AlwaysTransportFailureRunner(ReturningRunner):
    def run(self, assignment, paths):
        self.calls += 1
        raise PreActionTransportError("connect failed")


class StartedRunner(ReturningRunner):
    def run(self, assignment, paths):
        self.calls += 1
        raise BattleStartedWithoutResultError("started")


def _ledger():
    return ProtectedSplitLedger(source_sha256=LEDGER_HASH)


def _orchestrator(tmp_path, runner, updater):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    orchestrator = EvolutionOrchestrator(
        tmp_path / "evolution",
        snapshots=repository,
        runner=runner,
        updater=updater,
        protected_ledger=_ledger(),
    )
    return repository, parent, assignment, orchestrator


def _simple_updater():
    return PostBattleUpdater(
        author=ArtifactAuthor(),
        mechanics=AcceptingMechanicsValidator(),
        replay_judge=StaticReplayJudge({}),
    )


def test_orchestrator_result_first_resume_and_draft_tamper_rejection(tmp_path):
    updater = _simple_updater()
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    runner = ReturningRunner(_artifact(assignment))
    orchestrator = EvolutionOrchestrator(
        tmp_path / "evolution",
        snapshots=repository,
        runner=runner,
        updater=updater,
        protected_ledger=_ledger(),
    )

    result = orchestrator.run_assignment(assignment)
    assert repository.open(result.child_hash).parent_hash == parent.snapshot_hash
    event_types = [
        event["event_type"]
        for event in orchestrator.journal.for_assignment(assignment.assignment_id)
    ]
    assert event_types.index("battle_started") < event_types.index("result_committed")
    assert event_types.index("result_committed") < event_types.index(
        "postrun_draft_committed"
    )
    assert event_types.index("postrun_draft_committed") < event_types.index(
        "snapshot_published"
    )

    resumed = orchestrator.run_assignment(assignment)
    assert resumed.child_hash == result.child_hash
    assert resumed.resumed is True
    assert runner.calls == 1

    draft = orchestrator.paths_for(assignment).assignment_dir / "postrun/draft.json"
    draft.chmod(0o644)
    draft.write_bytes(draft.read_bytes() + b" ")
    with pytest.raises(FatalAssignmentError, match="draft digest"):
        orchestrator.run_assignment(assignment)


def test_orchestrator_recovers_atomic_draft_before_journal_crash(tmp_path, monkeypatch):
    updater = CountingUpdater(_simple_updater())
    repository, parent, assignment, orchestrator = _orchestrator(
        tmp_path,
        ReturningRunner(None),
        updater,
    )
    # Bind the fake runner to the actual assignment created by the fixture.
    orchestrator.runner.artifact = _artifact(assignment)
    original_append = orchestrator._append
    crashed = False

    def crash_after_atomic_draft(
        current_assignment, event_type, key_suffix, payload=None
    ):
        nonlocal crashed
        if event_type == "postrun_draft_committed" and not crashed:
            crashed = True
            raise KeyboardInterrupt("simulated crash after atomic draft install")
        return original_append(current_assignment, event_type, key_suffix, payload)

    monkeypatch.setattr(orchestrator, "_append", crash_after_atomic_draft)
    with pytest.raises(KeyboardInterrupt, match="atomic draft"):
        orchestrator.run_assignment(assignment)

    draft_path = (
        orchestrator.paths_for(assignment).assignment_dir / "postrun/draft.json"
    )
    assert draft_path.is_file()
    assert updater.calls == 1
    assert not any(
        event["event_type"] == "postrun_draft_committed"
        for event in orchestrator.journal.for_assignment(assignment.assignment_id)
    )

    monkeypatch.setattr(orchestrator, "_append", original_append)
    resumed = orchestrator.run_assignment(assignment)
    assert repository.open(resumed.child_hash).parent_hash == parent.snapshot_hash
    assert updater.calls == 1
    assert (
        sum(
            event["event_type"] == "postrun_draft_committed"
            for event in orchestrator.journal.for_assignment(assignment.assignment_id)
        )
        == 1
    )


def test_pre_action_retry_and_started_without_result_are_distinct(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)

    retry = RetryRunner(_artifact(assignment))
    orchestrator = EvolutionOrchestrator(
        tmp_path / "retry",
        snapshots=repository,
        runner=retry,
        updater=_simple_updater(),
        protected_ledger=_ledger(),
    )
    orchestrator.run_assignment(assignment)
    assert retry.calls == 3

    started = StartedRunner(_artifact(assignment))
    fatal = EvolutionOrchestrator(
        tmp_path / "started",
        snapshots=repository,
        runner=started,
        updater=_simple_updater(),
        protected_ledger=_ledger(),
    )
    with pytest.raises(FatalAssignmentError, match="started"):
        fatal.run_assignment(assignment)
    assert started.calls == 1


def test_pre_action_retry_budget_allows_initial_plus_three_retries(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)

    succeeds_on_fourth = ThreeFailureRunner(_artifact(assignment))
    successful = EvolutionOrchestrator(
        tmp_path / "successful",
        snapshots=repository,
        runner=succeeds_on_fourth,
        updater=_simple_updater(),
        protected_ledger=_ledger(),
    )
    successful.run_assignment(assignment)
    assert succeeds_on_fourth.calls == 4
    assert [
        event["payload"]["attempt"]
        for event in successful.journal.for_assignment(assignment.assignment_id)
        if event["event_type"] == "pre_action_transport_failure"
    ] == [1, 2, 3]

    always_fails = AlwaysTransportFailureRunner(_artifact(assignment))
    exhausted = EvolutionOrchestrator(
        tmp_path / "exhausted",
        snapshots=repository,
        runner=always_fails,
        updater=_simple_updater(),
        protected_ledger=_ledger(),
    )
    with pytest.raises(FatalAssignmentError, match="retries exhausted"):
        exhausted.run_assignment(assignment)
    assert always_fails.calls == 4
    assert [
        event["payload"]["attempt"]
        for event in exhausted.journal.for_assignment(assignment.assignment_id)
        if event["event_type"] == "pre_action_transport_failure"
    ] == [1, 2, 3, 4]


class AlwaysFailingUpdater:
    def __init__(self):
        self.calls = 0
        self.attempts = []

    def set_postrun_attempt(self, attempt):
        self.attempts.append(attempt)

    def update(self, parent, artifact, assignment):
        self.calls += 1
        raise RuntimeError("critic unavailable")


def test_postrun_retry_budget_allows_initial_plus_three_retries(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    runner = ReturningRunner(_artifact(assignment))
    updater = AlwaysFailingUpdater()
    orchestrator = EvolutionOrchestrator(
        tmp_path / "evolution",
        snapshots=repository,
        runner=runner,
        updater=updater,
        protected_ledger=_ledger(),
    )

    for _ in range(3):
        with pytest.raises(RuntimeError, match="critic unavailable"):
            orchestrator.run_assignment(assignment)
    with pytest.raises(PostrunExhaustedError):
        orchestrator.run_assignment(assignment)

    assert runner.calls == 1
    assert updater.calls == 4
    assert updater.attempts == [1, 2, 3, 4]
    assert [
        event["payload"]["attempt"]
        for event in orchestrator.journal.for_assignment(assignment.assignment_id)
        if event["event_type"] == "postrun_attempt_failed"
    ] == [1, 2, 3, 4]


class SequencedModel:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = 0

    def invoke_json(self, system_prompt, user_prompt):
        self.calls += 1
        return next(self.responses)


class CapturingModel(SequencedModel):
    def __init__(self, responses):
        super().__init__(responses)
        self.prompts = []

    def invoke_json(self, system_prompt, user_prompt):
        self.prompts.append((system_prompt, user_prompt))
        return super().invoke_json(system_prompt, user_prompt)


def _guide_episodes(matchup_key, prefix, count):
    return [
        {
            "episode_id": f"{prefix}-{index}",
            "matchup_key": matchup_key,
            "won": index % 2 == 0,
            "terminal_reason": "win" if index % 2 == 0 else "loss",
            "decision_segments": [],
        }
        for index in range(count)
    ]


def _guide_candidate(matchup_key, source_episode_ids, experience_index=1):
    return {
        "guide_id": "guide-selected",
        "matchup_key": matchup_key,
        "battle_format": "gen9ou",
        "mechanic_summary": "Preserve the speed check before committing the lead.",
        "confidence": 0.75,
        "sample_size": len(source_episode_ids),
        "source_episode_ids": list(source_episode_ids),
        "experience_index": experience_index,
        "updated_at": 0.0,
    }


def test_force_active_guide_accepts_one_fence_and_selects_one_group(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    selected_key = "ours-aa>theirs-aa@gen9ou"
    selected_ids = [f"aa-{index}" for index in range(4)]
    episodes = [
        *_guide_episodes("ours-a>theirs-a@gen9ou", "a", 3),
        *_guide_episodes("ours-b>theirs-b@gen9ou", "b", 4),
        *_guide_episodes(selected_key, "aa", 4),
    ]
    response = {"guide_candidate": _guide_candidate(selected_key, selected_ids)}
    raw = "```json\n" + json.dumps(response) + "\n```"
    battle_raw = json.dumps({"segment_annotations": [], "candidate_skill": {}})
    identity = ModelIdentity(
        backend="ollama:glm-5.2:cloud",
        model_version="glm-5.2",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    model = CapturingModel([battle_raw, raw])
    author = DurableModelAuthor(
        model=model,
        identity=identity,
        response_store=DurableResponseStore(tmp_path / "responses", identity),
        require_skill_candidate=True,
    )

    author._invoke_battle(_artifact(assignment), assignment)
    guide = author.consolidate_guide(episodes, _artifact(assignment), assignment)

    assert guide is not None
    assert guide["matchup_key"] == selected_key
    system_prompt, user_prompt = model.prompts[1]
    request = json.loads(user_prompt)
    assert list(request["eligible_directional_matchups"]) == [selected_key]
    assert request["response_contract"]["top_level_keys"] == ["guide_candidate"]
    assert set(
        request["response_contract"]["guide_candidate"]["when_object_exact_keys"]
    ) == {
        "guide_id",
        "matchup_key",
        "battle_format",
        "mechanic_summary",
        "confidence",
        "sample_size",
        "source_episode_ids",
        "experience_index",
        "updated_at",
    }
    field_contract = request["response_contract"]["guide_candidate"]["field_contract"]
    assert field_contract["matchup_key"] == selected_key
    assert field_contract["source_episode_ids"] == selected_ids
    assert field_contract["experience_index"] == 1
    assert field_contract["updated_at"] == 0.0
    assert "exactly one Pokemon directional matchup guide" in system_prompt
    assert "Do not return arrays of guides" in system_prompt
    records = {record["key"]: record for record in author.audit_records()}
    assert "diagnostic_normalizations" not in records["author-battle-attempt-1"]
    assert records["author-guide-attempt-1"]["diagnostic_normalizations"] == [
        "single_json_markdown_fence_removed"
    ]
    durable = json.loads(
        (tmp_path / "responses/author-guide-attempt-1.json").read_text()
    )
    assert durable["raw_response"] == raw
    assert durable["raw_response_sha256"] == hashlib.sha256(raw.encode()).hexdigest()
    assert (
        records["author-guide-attempt-1"]["raw_response_sha256"]
        == durable["raw_response_sha256"]
    )


def test_registered_guide_still_rejects_fenced_json(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    matchup_key = "ours>theirs@gen9ou"
    source_ids = [f"episode-{index}" for index in range(3)]
    response = {"guide_candidate": _guide_candidate(matchup_key, source_ids)}
    raw = "```json\n" + json.dumps(response) + "\n```"
    identity = ModelIdentity(
        backend="ollama:glm-5.1:cloud",
        model_version="glm-5.1",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    author = DurableModelAuthor(
        model=CapturingModel([raw]),
        identity=identity,
        response_store=DurableResponseStore(tmp_path / "responses", identity),
    )

    with pytest.raises(AuthoringError, match="not exact JSON"):
        author.consolidate_guide(
            _guide_episodes(matchup_key, "episode", 3),
            _artifact(assignment),
            assignment,
        )


def test_force_active_guide_rejects_multi_matchup_wrapper(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    matchup_key = "ours>theirs@gen9ou"
    source_ids = [f"episode-{index}" for index in range(3)]
    response = {
        "guide_candidate": {"matchups": [_guide_candidate(matchup_key, source_ids)]}
    }
    identity = ModelIdentity(
        backend="ollama:glm-5.2:cloud",
        model_version="glm-5.2",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    author = DurableModelAuthor(
        model=CapturingModel([json.dumps(response)]),
        identity=identity,
        response_store=DurableResponseStore(tmp_path / "responses", identity),
        require_skill_candidate=True,
    )

    with pytest.raises(
        AuthoringError,
        match="guide_candidate fields do not match MatchupGuide",
    ):
        author.consolidate_guide(
            _guide_episodes(matchup_key, "episode", 3),
            _artifact(assignment),
            assignment,
        )


def test_force_active_author_receives_compact_prior_memory_context(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    identity = ModelIdentity(
        backend="ollama:glm-5.2:cloud",
        model_version="glm-5.2",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    model = CapturingModel(['{"segment_annotations":[],"candidate_skill":{}}'])
    author = DurableModelAuthor(
        model=model,
        identity=identity,
        response_store=DurableResponseStore(tmp_path / "responses", identity),
        require_skill_candidate=True,
    )
    author.set_parent_context(
        SimpleNamespace(
            skills=(
                {
                    "skill_id": "existing",
                    "category": "combat",
                    "status": "active",
                    "trigger": {"decision_type": "normal_move"},
                    "policy": "Compare all legal actions against the win plan.",
                },
                {"skill_id": "retired", "status": "retired"},
            ),
            guides={
                "ours>theirs@gen9ou": {
                    "guide_id": "guide-1",
                    "matchup_key": "ours>theirs@gen9ou",
                    "mechanic_summary": "Preserve the late-game speed check.",
                    "sample_size": 3,
                }
            },
        )
    )

    author._invoke_battle(_artifact(assignment), assignment)

    request = json.loads(model.prompts[0][1])
    context = request["prior_memory_context"]
    assert [
        row["skill_id"] for row in context["existing_active_or_probation_skills"]
    ] == ["existing"]
    assert context["existing_matchup_guides"][0]["guide_id"] == "guide-1"
    assert "not evidence" in context["usage_note"]


def test_force_active_author_receives_gameplay_prompt_and_tool_knowledge(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    identity = ModelIdentity(
        backend="ollama:glm-5.2:cloud",
        model_version="glm-5.2",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    model = CapturingModel(['{"segment_annotations":[],"candidate_skill":{}}'])
    author = DurableModelAuthor(
        model=model,
        identity=identity,
        response_store=DurableResponseStore(tmp_path / "responses", identity),
        require_skill_candidate=True,
    )

    author._invoke_battle(_artifact(assignment), assignment)

    system, user = model.prompts[0]
    request = json.loads(user)
    knowledge = request["gameplay_knowledge_context"]
    assert knowledge["schema"] == "pokechamp-author-gameplay-knowledge-v1"
    trace = knowledge["decision_traces"][0]
    assert trace["prompt_checkpoints"][0]["user_prompt"] == (
        "Public battle state and tools."
    )
    assert trace["tool_resolutions"][0]["tool_result"] == '{"damage":42}'
    assert "switching cost" in system
    assert "validated_calculation" in system
    assert "attacker_side" in system
    assert "gameplay_knowledge_context" not in request["battle"]


def test_force_active_author_fails_closed_without_gameplay_knowledge(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    artifact = replace(_artifact(assignment), gameplay_knowledge_context={})
    identity = ModelIdentity(
        backend="ollama:glm-5.2:cloud",
        model_version="glm-5.2",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    author = DurableModelAuthor(
        model=CapturingModel([]),
        identity=identity,
        response_store=DurableResponseStore(tmp_path / "responses", identity),
        require_skill_candidate=True,
    )

    with pytest.raises(AuthoringError, match="requires gameplay knowledge"):
        author._invoke_battle(artifact, assignment)


def test_failed_author_response_uses_new_durable_attempt_key(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    runner = ReturningRunner(_artifact(assignment))
    identity = ModelIdentity(
        backend="ollama:glm-5.1:cloud",
        model_version="glm-5.1",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    response_store = DurableResponseStore(
        tmp_path / "evolution/lineages/L1/assignments/0001/postrun/raw-model-responses",
        identity,
    )
    model = SequencedModel(
        [
            "not-json",
            '{"segment_annotations":[],"candidate_skill":null}',
        ]
    )
    updater = PostBattleUpdater(
        author=DurableModelAuthor(
            model=model,
            identity=identity,
            response_store=response_store,
        ),
        mechanics=BuiltinPokemonMechanicsValidator(),
        replay_judge=DurableModelReplayJudge(
            model=model,
            identity=identity,
            response_store=response_store,
        ),
    )
    orchestrator = EvolutionOrchestrator(
        tmp_path / "evolution",
        snapshots=repository,
        runner=runner,
        updater=updater,
        protected_ledger=_ledger(),
    )

    with pytest.raises(Exception, match="exact JSON"):
        orchestrator.run_assignment(assignment)
    result = orchestrator.run_assignment(assignment)
    assert repository.open(result.child_hash).experience_index == 1
    assert model.calls == 2
    names = sorted(path.name for path in response_store.root.glob("*.json"))
    assert names == [
        "author-battle-attempt-1.json",
        "author-battle-attempt-2.json",
    ]


def test_model_author_rejects_nonfinite_annotation_but_retains_raw(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    identity = ModelIdentity(
        backend="ollama:glm-5.1:cloud",
        model_version="glm-5.1",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    store = DurableResponseStore(tmp_path / "responses", identity)
    raw = (
        '{"segment_annotations":[{"segment_id":"seg-1",'
        '"mistake":"mistake","correction":"correction",'
        '"importance":NaN}],"candidate_skill":null}'
    )
    author = DurableModelAuthor(
        model=SequencedModel([raw]),
        identity=identity,
        response_store=store,
    )

    with pytest.raises(AuthoringError, match="exact JSON"):
        author.build_episode(_artifact(assignment), assignment)

    record = json.loads((store.root / "author-battle-attempt-1.json").read_text())
    assert record["raw_response"] == raw


def test_model_author_hydrates_mistake_evidence_from_public_transition(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    identity = ModelIdentity(
        backend="ollama:glm-5.1:cloud",
        model_version="glm-5.1",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    response = json.dumps(
        {
            "segment_annotations": [
                {
                    "segment_id": "seg-1",
                    "mistake": "The action did not advance the public plan.",
                    "correction": "Compare the legal actions to that plan.",
                    "public_evidence_paths": [
                        "actual_action_id",
                        "public_snapshot.active_species",
                    ],
                    "importance": 5.0,
                }
            ],
            "candidate_skill": None,
        }
    )
    author = DurableModelAuthor(
        model=SequencedModel([response]),
        identity=identity,
        response_store=DurableResponseStore(tmp_path / "responses", identity),
    )

    episode = author.build_episode(_artifact(assignment), assignment)

    segment = episode["decision_segments"][0]
    assert segment["mistake_public_evidence"] == {
        "actual_action_id": segment["actual_action_id"],
        "public_snapshot.active_species": segment["public_snapshot"]["active_species"],
    }


def test_force_active_model_author_requires_one_candidate(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    identity = ModelIdentity(
        backend="ollama:glm-5.1:cloud",
        model_version="glm-5.1",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    model = CapturingModel(['{"segment_annotations":[],"candidate_skill":null}'])
    author = DurableModelAuthor(
        model=model,
        identity=identity,
        response_store=DurableResponseStore(tmp_path / "responses", identity),
        require_skill_candidate=True,
    )

    episode = author.build_episode(_artifact(assignment), assignment)
    with pytest.raises(AuthoringError, match="must emit candidate_skill"):
        author.propose_skill(_artifact(assignment), episode, assignment)

    assert "Emit exactly one candidate_skill object" in model.prompts[0][0]
    assert "required object" in model.prompts[0][1]
    system_prompt, user_prompt = model.prompts[0]
    candidate_fields = json.loads(user_prompt)["response_contract"][
        "candidate_skill_fields"
    ]
    contract = candidate_fields["trigger"]
    assert contract["allowed_keys"] == list(SkillTrigger.__dataclass_fields__)
    assert contract["recommended_when_no_additional_public_condition_is_certain"] == {
        "decision_type": "<source decision_type>"
    }
    assert contract["lead_requirement"] == {
        "decision_type": "lead",
        "requires_at_least_one_nonempty_roster_key": [
            "requires_own_team_species",
            "requires_any_own_team_species",
            "requires_opponent_team_species",
            "requires_any_opponent_team_species",
        ],
        "roster_source": "pre-decision preview only",
    }
    assert (
        "top-level candidate_skill field outside trigger"
        in candidate_fields["category"]
    )
    assert "category" not in contract["lead_requirement"]
    assert "top-level candidate_skill.category field (outside the trigger object)" in (
        system_prompt
    )
    assert 'exactly {"decision_type":"<source decision_type>"}' in system_prompt
    assert "own_active_species, opponent_active_species" in system_prompt


def test_force_active_author_normalizes_single_fence_and_redundant_aliases(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    identity = ModelIdentity(
        backend="ollama:glm-5.1:cloud",
        model_version="glm-5.1",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    response = {
        "segment_annotations": [
            {
                "segment_id": "seg-1",
                "mistake": "",
                "correction": "",
                "public_evidence_paths": [],
                "importance": 1.0,
            }
        ],
        "candidate_skill": {
            "skill_id": "L1-1-normalized",
            "name": "Ground the action",
            "category": "combat",
            "priority": 1.0,
            "confidence": 0.8,
            "status": "candidate",
            "trigger": {
                "type": "normal_move",
                "opponent_species_prefix": ["kingambit"],
            },
            "policy": "Prefer the grounded line.",
            "evidence_decision_ids": "seg-1",
            "supersedes_skill_ids": [],
        },
    }
    raw = "```json\n" + json.dumps(response) + "\n```"
    model = CapturingModel([raw])
    author = DurableModelAuthor(
        model=model,
        identity=identity,
        response_store=DurableResponseStore(tmp_path / "responses", identity),
        require_skill_candidate=True,
    )

    episode = author.build_episode(_artifact(assignment), assignment)
    candidate = author.propose_skill(_artifact(assignment), episode, assignment)

    assert candidate is not None
    assert candidate["skill_id"] == "forced-L1-1"
    assert "content" not in candidate
    assert candidate["evidence_decision_ids"] == ["seg-1"]
    assert candidate["trigger"] == {
        "decision_type": "normal_move",
        "opponent_species_prefix": ["kingambit"],
    }
    records = author.audit_records()
    assert records[0]["diagnostic_normalizations"] == [
        "single_json_markdown_fence_removed",
        "skill_id_bound_to_assignment",
        "trigger_alias_type_to_decision_type",
        "scalar_evidence_decision_id_wrapped",
    ]
    durable = json.loads(
        (tmp_path / "responses/author-battle-attempt-1.json").read_text()
    )
    assert durable["raw_response"] == raw
    assert durable["raw_response_sha256"] == hashlib.sha256(raw.encode()).hexdigest()


def test_force_active_author_removes_equal_redundant_trigger_alias(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    identity = ModelIdentity(
        backend="ollama:glm-5.1:cloud",
        model_version="glm-5.1",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    response = {
        "segment_annotations": [],
        "candidate_skill": {
            "name": "Preserve the grounded line",
            "category": "combat",
            "priority": 1.0,
            "confidence": 0.8,
            "status": "candidate",
            "trigger": {
                "decision_type": "normal_move",
                "type": "normal_move",
                "category": "normal_move",
                "opponent_species_prefix": ["kingambit"],
            },
            "policy": "Prefer the grounded legal action.",
            "evidence_decision_ids": ["seg-1"],
            "supersedes_skill_ids": [],
        },
    }
    model = CapturingModel([json.dumps(response)])
    author = DurableModelAuthor(
        model=model,
        identity=identity,
        response_store=DurableResponseStore(tmp_path / "responses", identity),
        require_skill_candidate=True,
    )

    episode = author.build_episode(_artifact(assignment), assignment)
    candidate = author.propose_skill(_artifact(assignment), episode, assignment)

    assert candidate is not None
    assert candidate["trigger"] == {
        "decision_type": "normal_move",
        "opponent_species_prefix": ["kingambit"],
    }
    assert author.audit_records()[0]["diagnostic_normalizations"] == [
        "skill_id_bound_to_assignment",
        "trigger_redundant_alias_type_removed",
        "trigger_redundant_alias_category_removed",
    ]


@pytest.mark.parametrize(
    "trigger",
    [
        {"decision_type": "normal_move", "category": "lead"},
        {"decision_type": "normal_move", "type": "lead", "category": "normal_move"},
        {"type": "lead", "category": "normal_move"},
        {"category": "invalid"},
        {"category": ["lead"]},
        {"decision_type": "invalid", "category": "invalid"},
    ],
)
def test_force_active_author_rejects_conflicting_or_invalid_trigger_aliases(
    tmp_path, trigger
):
    identity = ModelIdentity(
        backend="ollama:glm-5.1:cloud",
        model_version="glm-5.1",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    author = DurableModelAuthor(
        model=CapturingModel([]),
        identity=identity,
        response_store=DurableResponseStore(tmp_path / "responses", identity),
        require_skill_candidate=True,
    )
    assignment = Assignment(
        assignment_id="L1-1",
        lineage_id="L1",
        experience_index=1,
        pairing_id="pair-1",
        team_offset=0,
        seed=42,
        parent_hash="a" * 64,
        player_team_fingerprint=PLAYER_FP,
        opponent_team_fingerprint=OPPONENT_FP,
        manifest_path="train.json",
        manifest_hash="b" * 64,
    )

    with pytest.raises(
        AuthoringError, match="trigger aliases conflict with decision_type"
    ):
        author._normalize_required_candidate({"trigger": trigger}, assignment)


@pytest.mark.parametrize(
    "raw",
    [
        'prefix\n```json\n{"x":1}\n```',
        '```json\n{"x":1}\n```\nsuffix',
        '```json\n{"x":1}\n```\n```json\n{"x":2}\n```',
        "```json\n[]\n```",
        '```json\n{"x":NaN}\n```',
        '```JSON\n{"x":1}\n```',
        '```\n{"x":1}\n```',
    ],
)
def test_force_active_fenced_json_adapter_is_fail_closed(raw):
    with pytest.raises(AuthoringError):
        _parse_single_fenced_json_object(raw, "fixture")


def test_fenced_force_active_response_publishes_one_active_skill(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    identity = ModelIdentity(
        backend="ollama:glm-5.2:cloud",
        model_version="glm-5.2",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    response = {
        "segment_annotations": [
            {
                "segment_id": "seg-1",
                "mistake": "",
                "correction": "",
                "public_evidence_paths": [],
                "importance": 1.0,
            }
        ],
        "candidate_skill": {
            "skill_id": "L1-1-forced",
            "name": "Ground the action",
            "category": "combat",
            "priority": 1.0,
            "confidence": 0.8,
            "status": "candidate",
            "trigger": {
                "decision_type": "normal_move",
                "opponent_species_prefix": ["kingambit"],
            },
            "policy": "Prefer the grounded legal action.",
            "evidence_decision_ids": ["seg-1"],
            "supersedes_skill_ids": [],
        },
    }
    model = CapturingModel(["```json\n" + json.dumps(response) + "\n```"])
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

    draft = updater.update(parent, _artifact(assignment), assignment)

    assert draft.candidate_disposition == "forced_active"
    assert len(draft.skills) == 1
    assert draft.skills[0]["status"] == "active"
    assert draft.skills[0]["content"] == draft.skills[0]["policy"]
    assert draft.skills[0]["skill_id"] == "forced-L1-1"
    assert draft.skills[0]["provenance"]["model"] == "ollama:glm-5.2:cloud"
    assert draft.episodes[0]["provenance"]["model"] == "ollama:glm-5.2:cloud"
    assert draft.audit["author_records"][0]["diagnostic_normalizations"] == [
        "single_json_markdown_fence_removed",
        "skill_id_bound_to_assignment",
    ]


def test_registered_author_still_rejects_fenced_json(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    identity = ModelIdentity(
        backend="ollama:glm-5.1:cloud",
        model_version="glm-5.1",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    model = CapturingModel(
        ['```json\n{"segment_annotations":[],"candidate_skill":null}\n```']
    )
    author = DurableModelAuthor(
        model=model,
        identity=identity,
        response_store=DurableResponseStore(tmp_path / "responses", identity),
    )

    with pytest.raises(AuthoringError, match="not exact JSON"):
        author.build_episode(_artifact(assignment), assignment)


def test_force_active_author_feeds_hard_gate_detail_to_next_attempt(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    identity = ModelIdentity(
        backend="ollama:glm-5.1:cloud",
        model_version="glm-5.1",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    empty = '{"segment_annotations":[],"candidate_skill":null}'
    model = CapturingModel([empty, empty])
    author = DurableModelAuthor(
        model=model,
        identity=identity,
        response_store=DurableResponseStore(tmp_path / "responses", identity),
        require_skill_candidate=True,
    )

    author.build_episode(_artifact(assignment), assignment)
    author.record_diagnostic_rejection(
        "mechanics: Air Balloon does not grant Fighting immunity"
    )
    author.set_postrun_attempt(2)
    author.build_episode(_artifact(assignment), assignment)

    second_request = json.loads(model.prompts[1][1])
    assert second_request["previous_attempt_rejection"] == (
        "mechanics: Air Balloon does not grant Fighting immunity"
    )
    records = author.audit_records()
    assert records[1]["diagnostic_retry_feedback"] == (
        "mechanics: Air Balloon does not grant Fighting immunity"
    )


def test_force_active_author_feeds_normalization_error_to_next_attempt(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    identity = ModelIdentity(
        backend="ollama:glm-5.1:cloud",
        model_version="glm-5.1",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    conflicting = {
        "segment_annotations": [],
        "candidate_skill": {
            "trigger": {"decision_type": "normal_move", "category": "lead"}
        },
    }
    empty = {"segment_annotations": [], "candidate_skill": None}
    model = CapturingModel([json.dumps(conflicting), json.dumps(empty)])
    author = DurableModelAuthor(
        model=model,
        identity=identity,
        response_store=DurableResponseStore(tmp_path / "responses", identity),
        require_skill_candidate=True,
    )

    episode = author.build_episode(_artifact(assignment), assignment)
    with pytest.raises(AuthoringError, match="trigger aliases conflict"):
        author.propose_skill(_artifact(assignment), episode, assignment)
    author.set_postrun_attempt(2)
    author.build_episode(_artifact(assignment), assignment)

    expected = (
        "candidate normalization: diagnostic trigger aliases conflict with "
        "decision_type"
    )
    second_request = json.loads(model.prompts[1][1])
    assert second_request["previous_attempt_rejection"] == expected
    assert author.audit_records()[1]["diagnostic_retry_feedback"] == expected


def test_default_model_author_keeps_registered_prompt_bytes(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    identity = ModelIdentity(
        backend="ollama:glm-5.1:cloud",
        model_version="glm-5.1",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    model = CapturingModel(['{"segment_annotations":[],"candidate_skill":null}'])
    author = DurableModelAuthor(
        model=model,
        identity=identity,
        response_store=DurableResponseStore(tmp_path / "responses", identity),
    )

    author.build_episode(_artifact(assignment), assignment)

    assert hashlib.sha256(model.prompts[0][0].encode()).hexdigest() == (
        "7bce97e533dde75088a434abaf8dd3f9a9384a8d850844fc19a405dcb938ef42"
    )
    assert (
        json.loads(model.prompts[0][1])["response_contract"]["candidate_skill"]
        == "object with these fields, or null"
    )
    assert json.loads(model.prompts[0][1])["response_contract"][
        "candidate_skill_fields"
    ] == {
        "skill_id": "string",
        "name": "string",
        "category": "combat, general, or lead",
        "priority": "finite number",
        "confidence": "finite number",
        "status": "candidate",
        "trigger": (
            "non-wildcard typed public trigger object; lead requires "
            "requires_own_team_species and/or requires_opponent_team_species"
        ),
        "policy": "string",
        "content": "same policy string",
        "evidence_decision_ids": ["exactly one annotated segment_id"],
        "supersedes_skill_ids": ["optional existing skill IDs"],
    }


def test_model_author_rejects_nonpublic_mistake_evidence_path(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    assignment = _assignment(parent, manifest, digest)
    identity = ModelIdentity(
        backend="ollama:glm-5.1:cloud",
        model_version="glm-5.1",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    response = json.dumps(
        {
            "segment_annotations": [
                {
                    "segment_id": "seg-1",
                    "mistake": "Unsupported hidden inference.",
                    "correction": "Do something else.",
                    "public_evidence_paths": [
                        "actual_action_id",
                        "public_snapshot.hidden_item",
                    ],
                    "importance": 5.0,
                }
            ],
            "candidate_skill": None,
        }
    )
    author = DurableModelAuthor(
        model=SequencedModel([response]),
        identity=identity,
        response_store=DurableResponseStore(tmp_path / "responses", identity),
    )

    with pytest.raises(AuthoringError, match="public evidence paths"):
        author.build_episode(_artifact(assignment), assignment)


def test_model_judge_rejects_string_booleans_and_retains_raw(tmp_path):
    identity = ModelIdentity(
        backend="ollama:glm-5.1:cloud",
        model_version="glm-5.1",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    raw = (
        '{"action_id":"move:earthquake","parse_valid":"true",'
        '"legal":"true","helpful":"false","hard_harm":"false",'
        '"detail":"malformed"}'
    )
    store = DurableResponseStore(tmp_path / "responses", identity)
    judge = DurableModelReplayJudge(
        model=SequencedModel([raw]),
        identity=identity,
        response_store=store,
    )

    verdict = judge.evaluate(
        {"skill_id": "candidate"},
        {"seg-1": {"legal_action_ids": ["move:earthquake"]}},
        0,
    )

    assert verdict.parse_valid is False
    assert verdict.legal is False
    assert verdict.helpful is False
    assert verdict.hard_harm is False
    assert verdict.detail == "malformed judge response types"
    record = json.loads((store.root / "b3-attempt-1-0.json").read_text())
    assert record["raw_response"] == raw


def test_model_b3_prompt_projects_away_future_transition(tmp_path):
    identity = ModelIdentity(
        backend="ollama:glm-5.1:cloud",
        model_version="glm-5.1",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    model = CapturingModel(
        [
            json.dumps(
                {
                    "action_id": "lead:glimmora",
                    "parse_valid": True,
                    "legal": True,
                    "helpful": True,
                    "hard_harm": False,
                    "detail": "source-only decision",
                }
            )
        ]
    )
    judge = DurableModelReplayJudge(
        model=model,
        identity=identity,
        response_store=DurableResponseStore(tmp_path / "responses", identity),
    )
    evidence = {
        "preview-seg": {
            "segment_id": "preview-seg",
            "public_snapshot": {"decision_type": "lead", "turn": 0},
            "legal_action_ids": ["lead:glimmora", "lead:dragapult"],
            "proposed_action_id": "lead:dragapult",
            "actual_action_id": "lead:glimmora",
            "next_public_snapshot": {"opponent_active_species": "samurotthisui"},
            "battle_outcome": "win",
            "mistake": "hindsight annotation",
            "correction": "hindsight correction",
        }
    }

    verdict = judge.evaluate({"skill_id": "lead-skill"}, evidence, 0)

    assert verdict.legal is True
    prompt = json.loads(model.prompts[0][1])
    projected = prompt["evidence"]["preview-seg"]
    assert set(projected) == {
        "segment_id",
        "public_snapshot",
        "legal_action_ids",
    }
    serialized = model.prompts[0][1]
    for forbidden in (
        "next_public_snapshot",
        "battle_outcome",
        "actual_action_id",
        "proposed_action_id",
        "hindsight annotation",
        "samurotthisui",
    ):
        assert forbidden not in serialized


def test_durable_model_response_detects_raw_tampering(tmp_path):
    identity = ModelIdentity(
        backend="ollama:glm-5.1:cloud",
        model_version="glm-5.1",
        temperature=0.3,
        prompt_hash="q" * 64,
    )
    model = SequencedModel(['{"value":1}'])
    store = DurableResponseStore(tmp_path / "responses", identity)
    assert (
        store.get_or_invoke(
            "response-key",
            system_prompt="system",
            user_prompt="user",
            model=model,
        )
        == '{"value":1}'
    )
    path = store.root / "response-key.json"
    value = json.loads(path.read_text())
    value["raw_response"] = '{"value":2}'
    path.chmod(0o644)
    path.write_text(json.dumps(value), encoding="utf-8")

    with pytest.raises(AuthoringError, match="digest mismatch"):
        store.get_or_invoke(
            "response-key",
            system_prompt="system",
            user_prompt="user",
            model=model,
        )
    assert model.calls == 1


def test_assignment_provenance_rejections(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    parent = _root(repository)
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    base = _assignment(parent, manifest, digest)
    orchestrator = EvolutionOrchestrator(
        tmp_path / "evolution",
        snapshots=repository,
        runner=ReturningRunner(_artifact(base)),
        updater=_simple_updater(),
        protected_ledger=_ledger(),
    )

    for bad in (
        replace(base, manifest_path=""),
        replace(base, manifest_hash=""),
        replace(base, player_team_fingerprint=""),
        replace(base, opponent_team_fingerprint=""),
    ):
        with pytest.raises(FatalAssignmentError, match="provenance missing"):
            orchestrator._assert_assignment_provenance(bad)

    with pytest.raises(FatalAssignmentError, match="digest mismatch"):
        orchestrator._assert_assignment_provenance(
            replace(base, manifest_hash="f" * 64)
        )

    symlink = tmp_path / "manifest-link.json"
    symlink.symlink_to(manifest)
    with pytest.raises(FatalAssignmentError, match="missing/invalid"):
        orchestrator._assert_assignment_provenance(
            replace(base, manifest_path=str(symlink))
        )

    non_v3 = tmp_path / "non-v3.json"
    non_v3_digest = _write_manifest(non_v3, schema="legacy-manifest")
    with pytest.raises(FatalAssignmentError, match="immutable v3"):
        orchestrator._assert_assignment_provenance(
            replace(
                base,
                manifest_path=str(non_v3),
                manifest_hash=non_v3_digest,
            )
        )

    wrong_ledger = EvolutionOrchestrator(
        tmp_path / "wrong-ledger",
        snapshots=repository,
        runner=ReturningRunner(_artifact(base)),
        updater=_simple_updater(),
        protected_ledger=ProtectedSplitLedger(source_sha256="e" * 64),
    )
    with pytest.raises(FatalAssignmentError, match="ledger/manifest"):
        wrong_ledger._assert_assignment_provenance(base)

    non_train = tmp_path / "non-train.json"
    non_train_digest = _write_manifest(non_train, split="dev")
    with pytest.raises(FatalAssignmentError, match="immutable v3"):
        orchestrator._assert_assignment_provenance(
            replace(
                base,
                manifest_path=str(non_train),
                manifest_hash=non_train_digest,
            )
        )

    wrong_row = tmp_path / "wrong-row.json"
    wrong_digest = _write_manifest(wrong_row, player_fp="d" * 64)
    with pytest.raises(FatalAssignmentError, match="fingerprint mismatch"):
        orchestrator._assert_assignment_provenance(
            replace(
                base,
                manifest_path=str(wrong_row),
                manifest_hash=wrong_digest,
            )
        )

    with pytest.raises(FatalAssignmentError, match="row is missing"):
        orchestrator._assert_assignment_provenance(replace(base, team_offset=1))


def test_orchestrator_rejects_cross_lineage_parent_and_index_above_s30(tmp_path):
    repository = SnapshotRepository(tmp_path / "snapshots")
    root = _root(repository)
    foreign = repository.publish(
        parent_hash=root.snapshot_hash,
        experience_index=1,
        lineage_id="L2",
        assignment_id="L2-1",
        episodes=({"episode_id": "foreign-episode"},),
        guides={},
        skills=(),
        audit={},
        allowed_changes=frozenset({"episodes"}),
    )
    manifest = tmp_path / "train.json"
    digest = _write_manifest(manifest)
    base = _assignment(root, manifest, digest)
    cross_lineage = replace(
        base,
        assignment_id="L1-2",
        experience_index=2,
        parent_hash=foreign.snapshot_hash,
    )
    orchestrator = EvolutionOrchestrator(
        tmp_path / "evolution",
        snapshots=repository,
        runner=ReturningRunner(_artifact(cross_lineage)),
        updater=_simple_updater(),
        protected_ledger=_ledger(),
    )

    with pytest.raises(FatalAssignmentError, match="another lineage"):
        orchestrator.run_assignment(cross_lineage)
    with pytest.raises(FatalAssignmentError, match="exceeds S30"):
        orchestrator.run_assignment(
            replace(base, experience_index=31, assignment_id="L1-31")
        )
