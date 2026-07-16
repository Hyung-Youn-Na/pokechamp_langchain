from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from pokechamp.memory import build_preview_memory_snapshot, build_provenance
from tests.memory_helpers import make_snapshot

from pokechamp.memory.evolution.models import Assignment, RunnerPaths
from pokechamp.memory.evolution.runner import (
    RunnerContractError,
    SubprocessBattleRunner,
    SubprocessRunnerConfig,
)
from pokechamp.memory.evolution.snapshots import SnapshotRepository


PLAYER_FP = "a" * 64
OPPONENT_FP = "b" * 64
MANIFEST_HASH = "c" * 64


def _lead_snapshot(battle_tag: str, experience_index: int):
    own_species = (
        "Dragonite",
        "Gholdengo",
        "Great Tusk",
        "Kingambit",
        "Rillaboom",
        "Slowking-Galar",
    )
    opponent_species = (
        "Gliscor",
        "Kingambit",
        "Ogerpon-Wellspring",
        "Raging Bolt",
        "Samurott-Hisui",
        "Zamazenta",
    )

    def own(species):
        return SimpleNamespace(
            species=species,
            type_1=None,
            type_2=None,
            ability=None,
            item=None,
            moves={},
            base_stats={},
        )

    def opponent(species):
        return SimpleNamespace(
            species=species,
            type_1=None,
            type_2=None,
            possible_abilities=(),
            base_stats={},
        )

    battle = SimpleNamespace(
        battle_tag=battle_tag,
        team={str(index): own(species) for index, species in enumerate(own_species)},
        _teampreview_opponent_team=[opponent(species) for species in opponent_species],
    )
    return build_preview_memory_snapshot(
        battle,
        "gen9ou",
        build_provenance(model="test"),
        snapshot_id="lead-source",
        timestamp=1.0,
        experience_index=experience_index,
    )


def _descriptor(path: Path) -> dict:
    raw = path.read_bytes()
    return {
        "path": str(path.resolve()),
        "exists": True,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw),
    }


def _absent_descriptor(path: Path) -> dict:
    return {
        "path": str(path.resolve()),
        "exists": False,
        "sha256": None,
        "bytes": 0,
    }


def _write_jsonl(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
    )


def _fixture(tmp_path):
    snapshot_root = tmp_path / "snapshots"
    repository = SnapshotRepository(snapshot_root)
    parent = repository.publish(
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
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}\n", encoding="utf-8")
    assignment = Assignment(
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
        manifest_hash=MANIFEST_HASH,
    )
    assignment_dir = tmp_path / "evolution/L1/0001"
    paths = RunnerPaths(
        assignment_dir=assignment_dir,
        result_path=assignment_dir / "battle-result.json",
        lifecycle_path=assignment_dir / "battle-lifecycle.jsonl",
        log_dir=assignment_dir / "battle",
    )
    runner = SubprocessBattleRunner(
        SubprocessRunnerConfig(
            snapshot_root=snapshot_root,
            team_manifest=manifest,
            base_args=(
                "--player_backend",
                "ollama/glm-5.1:cloud",
                "--player_name",
                "pokechamp",
                "--player_prompt_algo",
                "react",
                "--opponent_name",
                "abyssal",
                "--temperature",
                "0.3",
                "--max_tokens",
                "8192",
                "--max_tool_calls",
                "5",
                "--battle_format",
                "gen9ou",
                "--enable_llm_lead_selection",
            ),
        )
    )
    return parent, assignment, paths, runner


def _envelope(tmp_path, parent, assignment, paths, *, rows=None, terminal_rows=None):
    source = make_snapshot(
        snapshot_id="source",
        battle_tag="battle-1",
        battle_format="gen9ou",
        available_actions=("earthquake",),
        experience_index=1,
    )
    terminal = make_snapshot(
        snapshot_id="terminal",
        battle_tag="battle-1",
        battle_format="gen9ou",
        turn=6,
        available_actions=(),
        experience_index=1,
    )
    preview_system_prompt = "Choose the optimal lead and team order."
    preview_user_prompt = """Your Team (choose the best lead):
1. Dragonite (DRAGON/FLYING)
2. Gholdengo (STEEL/GHOST)
3. Great Tusk (GROUND/FIGHTING)
4. Kingambit (DARK/STEEL)
5. Rillaboom (GRASS)
6. Slowking-Galar (POISON/PSYCHIC)

Opponent's Team (species/types only - moves/items unknown):
- Gliscor (GROUND/FLYING)
"""
    preview_prompt_hash = hashlib.sha256(
        "\n\0\n".join((preview_system_prompt, preview_user_prompt)).encode("utf-8")
    ).hexdigest()
    lead = _lead_snapshot("battle-1", 1)
    lead_row = {
        "battle_tag": "battle-1",
        "battle_format": "gen9ou",
        "turn": 0,
        "decision_index": 0,
        "decision_type": "lead",
        "experience_index": 1,
        "memory_mode": "read_only",
        "memory_layers": "both",
        "snapshot_id": lead.snapshot_id,
        "snapshot_fingerprint": lead.fingerprint(),
        "snapshot": lead.to_dict(),
        "actual_action_id": "lead:dragonite",
        "proposed_action_id": "lead:dragonite",
        "legal": True,
        "parse_valid": True,
        "fallback_used": False,
        "fallback_reason": "",
        "legal_action_count": 6,
        "prompt_hash": preview_prompt_hash,
        "raw_action": "{'lead': 'dragonite'}",
        "action_chosen": '{"lead":"dragonite"}',
        "retrieved_skill_ids": [],
        "retrieved_episode_ids": [],
        "guide_id": None,
        "estimated_tokens": 0,
        "failopen": False,
    }
    default_rows = [
        {
            "battle_tag": "battle-1",
            "battle_format": "gen9ou",
            "turn": 5,
            "decision_index": 0,
            "experience_index": 1,
            "memory_mode": "read_only",
            "snapshot": source.to_dict(),
            "actual_action_id": "move:earthquake",
            "proposed_action_id": "move:earthquake",
            "parse_valid": True,
            "legal": True,
            "fallback_used": False,
            "fallback_reason": "",
            "prompt_hash": "a" * 64,
            "raw_action": {"move": "earthquake"},
            "action_source_response": '{"move":"earthquake"}',
            "action_parse_mode": "json",
            "retrieved_skill_ids": ["probation-1"],
            "retrieved_episode_ids": ["episode-1"],
        },
        lead_row,
    ]
    default_terminal = [
        {
            "event_type": "terminal",
            "battle_tag": "battle-1",
            "battle_format": "gen9ou",
            "experience_index": 1,
            "snapshot": terminal.to_dict(),
            "result": {"outcome": "win"},
        }
    ]
    decisions_path = paths.log_dir / "memory/decisions.jsonl"
    terminal_path = paths.log_dir / "memory/terminal.jsonl"
    llm_path = paths.log_dir / "langgraph_llm_log.jsonl"
    tool_path = paths.log_dir / "langgraph_tool_log.jsonl"
    preview_path = paths.log_dir / "preview_llm_log.jsonl"
    _write_jsonl(decisions_path, default_rows if rows is None else rows)
    _write_jsonl(
        terminal_path, default_terminal if terminal_rows is None else terminal_rows
    )
    _write_jsonl(
        llm_path,
        [
            {
                "battle_tag": "battle-1",
                "turn": 5,
                "decision_index": 0,
                "llm_call_in_turn": 1,
                "system_prompt": "Choose one legal action.",
                "user_prompt": "Public battle state.",
                "llm_response": '{"move":"earthquake"}',
                "tool_calls": None,
                "provider_metadata": {
                    "provider_model": "glm-5.1",
                    "endpoint_mode": "local_client",
                },
            }
        ],
    )
    attempt_usage = [
        {
            "attempt": 1,
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "response_empty": False,
            "error_type": None,
            "provider_model": "glm-5.1",
            "endpoint_mode": "local_client",
        }
    ]
    preview_row = {
        "battle_tag": "battle-1",
        "status": "llm_ok",
        "order": "123456",
        "response": '{"team_order":"123456"}',
        "system_prompt": preview_system_prompt,
        "user_prompt": preview_user_prompt,
        "attempt_count": 1,
        "attempt_usage": attempt_usage,
        "memory_decision": {
            "snapshot_id": lead.snapshot_id,
            "snapshot_fingerprint": lead.fingerprint(),
            "decision_type": "lead",
            "prompt_hash": preview_prompt_hash,
            "proposed_action_id": "lead:dragonite",
            "actual_action_id": "lead:dragonite",
            "legal_action_ids": list(lead.available_actions),
            "memory_telemetry": {
                "snapshot_id": lead.snapshot_id,
                "decision_type": "lead",
                "estimated_tokens": 0,
                "retrieved_estimated_tokens": 0,
                "retrieval_latency_ms": 0.1,
                "failopen": False,
                "mode": "read_only",
                "layers": "both",
                "injected": True,
                "l4_episode_count": 0,
                "l5_skill_count": 0,
                "guide_hit": False,
                "skill_ids": [],
                "episode_ids": [],
                "guide_id": None,
            },
        },
    }
    _write_jsonl(preview_path, [preview_row])
    envelope = {
        "schema": "pokechamp-evolution-battle-result-v1",
        "assignment_id": assignment.assignment_id,
        "config": {
            "algorithm": "react",
            "backend": "ollama/glm-5.1:cloud",
            "llm_endpoint_mode": "local_client",
            "player_name": "pokechamp",
            "opponent_name": "abyssal",
            "temperature": 0.3,
            "max_tokens": 8192,
            "max_tool_calls": 5,
            "enable_llm_lead_selection": True,
            "preview_memory_enabled": True,
            "battle_format": "gen9ou",
            "seed": 42,
            "team_manifest_hash": f"sha256:{MANIFEST_HASH}",
            "team_offset": 0,
            "memory_snapshot": parent.snapshot_hash,
            "memory_snapshot_hash": parent.snapshot_hash,
            "memory_store_hash_start": "store-hash",
            "memory_experience_index": 1,
            "memory_mode": "read_only",
            "memory_layers": "both",
            "prompt_contract_hash": "p" * 64,
        },
        "provenance": {
            "model": "ollama/glm-5.1:cloud",
            "prompt_algo": "react",
            "model_version": "glm-5.1",
            "temperature": 0.3,
            "prompt_hash": "p" * 64,
        },
        "battle": {
            "battle_tag": "battle-1",
            "outcome": "win",
            "turns": 6,
            "finished": True,
            "memory_store_mutated": False,
            "memory_snapshot_hash": parent.snapshot_hash,
            "memory_store_hash_start": "store-hash",
            "memory_store_hash_end": "store-hash",
            "team_integrity_verified": True,
            "terminal_telemetry_recorded": True,
            "expected_player_team_fingerprint": PLAYER_FP,
            "actual_player_team_fingerprint": PLAYER_FP,
            "expected_opponent_team_fingerprint": OPPONENT_FP,
            "actual_opponent_team_fingerprint": OPPONENT_FP,
            "memory": {
                "memory_decisions_total": len(default_rows if rows is None else rows)
            },
            "llm_calls": 1,
            "json_parse_failures": 0,
            "action_fallbacks": 0,
            "preview_status": "llm_ok",
            "preview_retry": {
                "attempt_count": 1,
                "attempt_usage": attempt_usage,
            },
            "preview_usage_complete": True,
            "token_accounting_verified": True,
        },
        "artifacts": {
            "log_dir": str(paths.log_dir.resolve()),
            "decisions_jsonl": _descriptor(decisions_path),
            "terminal_jsonl": _descriptor(terminal_path),
            "langgraph_llm_log": _descriptor(llm_path),
            "langgraph_tool_log": _absent_descriptor(tool_path),
            "preview_llm_log": _descriptor(preview_path),
        },
    }
    paths.result_path.parent.mkdir(parents=True, exist_ok=True)
    paths.result_path.write_text(json.dumps(envelope), encoding="utf-8")
    return envelope, default_rows, default_terminal


def _rewrite_turn_action_evidence(paths, envelope, *, action_id, llm_response):
    decisions_path = paths.log_dir / "memory/decisions.jsonl"
    decision_rows = [
        json.loads(line) for line in decisions_path.read_text().splitlines()
    ]
    decision = next(row for row in decision_rows if row["turn"] == 5)
    source = make_snapshot(
        snapshot_id="source",
        battle_tag="battle-1",
        battle_format="gen9ou",
        available_actions=(action_id,),
        can_tera=action_id.endswith(":tera"),
        experience_index=1,
    )
    kind, target, *modifiers = action_id.split(":")
    raw_action = {kind: target}
    if kind == "move" and "tera" in modifiers:
        raw_action = {"move": target, "tera": True}
    elif kind == "move" and "dynamax" in modifiers:
        raw_action = {"move": target, "dynamax": True}
    decision.update(
        {
            "snapshot": source.to_dict(),
            "snapshot_id": source.snapshot_id,
            "snapshot_fingerprint": source.fingerprint(),
            "legal_action_count": 1,
            "actual_action_id": action_id,
            "proposed_action_id": action_id,
            "parse_valid": True,
            "legal": True,
            "raw_action": raw_action,
            "action_chosen": llm_response,
            "action_source_response": llm_response,
            "action_parse_mode": "json",
        }
    )
    _write_jsonl(decisions_path, decision_rows)
    envelope["artifacts"]["decisions_jsonl"] = _descriptor(decisions_path)

    llm_path = paths.log_dir / "langgraph_llm_log.jsonl"
    llm_rows = [json.loads(line) for line in llm_path.read_text().splitlines()]
    llm_rows[-1]["llm_response"] = llm_response
    _write_jsonl(llm_path, llm_rows)
    envelope["artifacts"]["langgraph_llm_log"] = _descriptor(llm_path)
    paths.result_path.write_text(json.dumps(envelope), encoding="utf-8")


def _rewrite_turn_prose_action_evidence(paths, envelope, *, llm_response):
    decisions_path = paths.log_dir / "memory/decisions.jsonl"
    decision_rows = [
        json.loads(line) for line in decisions_path.read_text().splitlines()
    ]
    decision = next(row for row in decision_rows if row["turn"] == 5)
    decision.update(
        {
            "proposed_action_id": None,
            "parse_valid": False,
            "legal": True,
            "fallback_used": True,
            "fallback_reason": "prose_action_fallback",
            "raw_action": None,
            "action_chosen": None,
            "action_source_response": llm_response,
            "action_parse_mode": "prose",
        }
    )
    _write_jsonl(decisions_path, decision_rows)
    envelope["artifacts"]["decisions_jsonl"] = _descriptor(decisions_path)

    llm_path = paths.log_dir / "langgraph_llm_log.jsonl"
    llm_rows = [json.loads(line) for line in llm_path.read_text().splitlines()]
    llm_rows[-1]["llm_response"] = llm_response
    _write_jsonl(llm_path, llm_rows)
    envelope["artifacts"]["langgraph_llm_log"] = _descriptor(llm_path)
    envelope["battle"]["json_parse_failures"] = 1
    envelope["battle"]["action_fallbacks"] = 1
    paths.result_path.write_text(json.dumps(envelope), encoding="utf-8")


def _rewrite_graph_invocation_failure(paths, envelope):
    decisions_path = paths.log_dir / "memory/decisions.jsonl"
    decision_rows = [
        json.loads(line) for line in decisions_path.read_text().splitlines()
    ]
    decision = next(row for row in decision_rows if row["turn"] == 5)
    decision.update(
        {
            "proposed_action_id": None,
            "parse_valid": False,
            "legal": False,
            "fallback_used": True,
            "fallback_reason": "graph_invocation_error",
            "raw_action": None,
            "action_chosen": None,
            "action_source_response": "",
            "action_parse_mode": "",
        }
    )
    _write_jsonl(decisions_path, decision_rows)
    envelope["artifacts"]["decisions_jsonl"] = _descriptor(decisions_path)

    common = {
        "battle_tag": "battle-1",
        "turn": 5,
        "decision_index": 0,
        "system_prompt": "Choose one legal action.",
        "user_prompt": "Public battle state.",
    }
    llm_rows = [
        {
            **common,
            "llm_call_in_turn": index,
            "llm_call_status": "success",
            "llm_response": "analysis",
            "tool_calls": None,
            "provider_metadata": {
                "provider_model": "glm-5.1",
                "endpoint_mode": "local_client",
            },
        }
        for index in (1, 2)
    ]
    llm_rows.append(
        {
            **common,
            "llm_call_in_turn": 3,
            "llm_call_status": "error",
            "error": "provider status 500",
            "error_type": "ResponseError",
            "prompts_text": ["Public battle state."],
            "messages_full": None,
        }
    )
    llm_path = paths.log_dir / "langgraph_llm_log.jsonl"
    _write_jsonl(llm_path, llm_rows)
    envelope["artifacts"]["langgraph_llm_log"] = _descriptor(llm_path)
    envelope["config"]["llm_call_count_semantics"] = "provider_attempts_v2"
    envelope["battle"].update(
        {
            "llm_calls": 3,
            "llm_call_count_semantics": "provider_attempts_v2",
            "json_parse_failures": 1,
            "action_fallbacks": 1,
            "graph_invocation_errors": 1,
        }
    )
    paths.result_path.write_text(json.dumps(envelope), encoding="utf-8")


def test_nested_result_hydrates_rich_transitions_and_command_contract(tmp_path):
    parent, assignment, paths, runner = _fixture(tmp_path)
    _envelope(tmp_path, parent, assignment, paths)

    artifact = runner.read_result(paths.result_path, assignment)
    assert artifact.outcome == "win"
    assert artifact.decision_segments[0]["actual_action_id"] == "lead:dragonite"
    assert artifact.decision_segments[0]["next_public_snapshot"]["snapshot_id"] == (
        "source"
    )
    assert artifact.decision_segments[1]["actual_action_id"] == "move:earthquake"
    assert artifact.decision_segments[1]["next_public_snapshot"]["snapshot_id"] == (
        "terminal"
    )
    assert artifact.skill_exposures == (
        {
            "skill_id": "probation-1",
            "segment_id": "battle-1:5:0",
            "source": "retrieval_telemetry",
        },
    )

    command = runner.build_command(assignment, paths)
    assert command[command.index("--N") + 1] == "1"
    assert command[command.index("--team_offset") + 1] == "0"
    assert command[command.index("--memory_store") + 1] == str(
        runner.config.snapshot_root
    )
    assert command[command.index("--memory_snapshot") + 1] == parent.snapshot_hash
    assert command[command.index("--memory_experience_index") + 1] == "1"


def test_hydrator_accepts_exact_semantic_tera_action_response(tmp_path):
    parent, assignment, paths, runner = _fixture(tmp_path)
    envelope, _rows, _terminals = _envelope(tmp_path, parent, assignment, paths)
    _rewrite_turn_action_evidence(
        paths,
        envelope,
        action_id="move:terablast:tera",
        llm_response='{"terastallize":"terablast"}',
    )

    artifact = runner.read_result(paths.result_path, assignment)

    assert artifact.decision_segments[1]["proposed_action_id"] == (
        "move:terablast:tera"
    )


def test_hydrator_accepts_exact_prose_action_fallback(tmp_path):
    parent, assignment, paths, runner = _fixture(tmp_path)
    envelope, _rows, _terminals = _envelope(tmp_path, parent, assignment, paths)
    response = "Recommendation:\nUse earthquake now."
    _rewrite_turn_prose_action_evidence(
        paths,
        envelope,
        llm_response=response,
    )

    artifact = runner.read_result(paths.result_path, assignment)

    decision = artifact.decision_segments[1]
    assert decision["actual_action_id"] == "move:earthquake"
    assert decision["proposed_action_id"] is None
    assert decision["importance"] == 4.0


def test_hydrator_accepts_indexed_provider_error_after_completed_graph_calls(
    tmp_path,
):
    parent, assignment, paths, runner = _fixture(tmp_path)
    envelope, _rows, _terminals = _envelope(tmp_path, parent, assignment, paths)
    _rewrite_graph_invocation_failure(paths, envelope)

    artifact = runner.read_result(paths.result_path, assignment)

    decision = artifact.decision_segments[1]
    assert decision["actual_action_id"] == "move:earthquake"
    assert decision["importance"] == 4.0


def test_hydrator_rejects_v2_provider_attempt_cardinality_mismatch(tmp_path):
    parent, assignment, paths, runner = _fixture(tmp_path)
    envelope, _rows, _terminals = _envelope(tmp_path, parent, assignment, paths)
    _rewrite_graph_invocation_failure(paths, envelope)
    envelope["battle"]["llm_calls"] = 2
    paths.result_path.write_text(json.dumps(envelope), encoding="utf-8")

    with pytest.raises(RunnerContractError, match="cardinality mismatch"):
        runner.read_result(paths.result_path, assignment)


def test_hydrator_accepts_narrow_legacy_failed_graph_counter_semantics(tmp_path):
    parent, assignment, paths, runner = _fixture(tmp_path)
    envelope, _rows, _terminals = _envelope(tmp_path, parent, assignment, paths)
    _rewrite_graph_invocation_failure(paths, envelope)
    envelope["config"].pop("llm_call_count_semantics")
    envelope["battle"].pop("llm_call_count_semantics")
    envelope["battle"]["llm_calls"] = 0
    llm_path = paths.log_dir / "langgraph_llm_log.jsonl"
    llm_rows = [json.loads(line) for line in llm_path.read_text().splitlines()]
    for row in llm_rows:
        row.pop("llm_call_status")
    llm_rows[-1].pop("llm_call_in_turn")
    _write_jsonl(llm_path, llm_rows)
    envelope["artifacts"]["langgraph_llm_log"] = _descriptor(llm_path)
    paths.result_path.write_text(json.dumps(envelope), encoding="utf-8")

    artifact = runner.read_result(paths.result_path, assignment)

    assert artifact.decision_segments[1]["actual_action_id"] == "move:earthquake"
    assert artifact.decision_segments[1]["importance"] == 4.0


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("raw_action", {"move": "earthquake"}),
        ("action_chosen", '{"move":"earthquake"}'),
        ("fallback_reason", "invalid_or_missing_action"),
        ("legal", False),
    ),
)
def test_hydrator_rejects_inconsistent_prose_action_fallback(tmp_path, field, value):
    parent, assignment, paths, runner = _fixture(tmp_path)
    envelope, _rows, _terminals = _envelope(tmp_path, parent, assignment, paths)
    _rewrite_turn_prose_action_evidence(
        paths,
        envelope,
        llm_response="Recommendation:\nUse earthquake now.",
    )
    decisions_path = paths.log_dir / "memory/decisions.jsonl"
    decisions = [json.loads(line) for line in decisions_path.read_text().splitlines()]
    next(row for row in decisions if row["turn"] == 5)[field] = value
    _write_jsonl(decisions_path, decisions)
    envelope["artifacts"]["decisions_jsonl"] = _descriptor(decisions_path)
    paths.result_path.write_text(json.dumps(envelope), encoding="utf-8")

    with pytest.raises(RunnerContractError, match="prose action fallback"):
        runner.read_result(paths.result_path, assignment)


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("json_parse_failures", 1),
        ("action_fallbacks", 1),
        ("json_parse_failures", -1),
        ("action_fallbacks", None),
    ),
)
def test_hydrator_rejects_battle_fallback_counter_mismatch(tmp_path, field, value):
    parent, assignment, paths, runner = _fixture(tmp_path)
    envelope, _rows, _terminals = _envelope(tmp_path, parent, assignment, paths)
    if value is None:
        envelope["battle"].pop(field)
    else:
        envelope["battle"][field] = value
    paths.result_path.write_text(json.dumps(envelope), encoding="utf-8")

    with pytest.raises(RunnerContractError, match="fallback|must be an integer"):
        runner.read_result(paths.result_path, assignment)


@pytest.mark.parametrize(
    "llm_response",
    (
        '{"move":"terablast"}',
        '{"dynamax":"terablast"}',
        '{"terastallize":"protect"}',
    ),
)
def test_hydrator_rejects_tera_modifier_conflict_or_absence(tmp_path, llm_response):
    parent, assignment, paths, runner = _fixture(tmp_path)
    envelope, _rows, _terminals = _envelope(tmp_path, parent, assignment, paths)
    _rewrite_turn_action_evidence(
        paths,
        envelope,
        action_id="move:terablast:tera",
        llm_response=llm_response,
    )

    with pytest.raises(RunnerContractError, match="differs from proposed/raw action"):
        runner.read_result(paths.result_path, assignment)


def test_hydrator_joins_canonical_tool_resolution_by_call_id(tmp_path):
    parent, assignment, paths, runner = _fixture(tmp_path)
    envelope, _rows, _terminals = _envelope(tmp_path, parent, assignment, paths)
    llm_path = paths.log_dir / "langgraph_llm_log.jsonl"
    tool_path = paths.log_dir / "langgraph_tool_log.jsonl"
    llm_rows = [json.loads(line) for line in llm_path.read_text().splitlines()]
    llm_rows[0]["tool_calls"] = [
        {
            "id": "call-damage-1",
            "name": "calculate_damage",
            "args": {"move_name": "earthquake"},
        }
    ]
    _write_jsonl(llm_path, llm_rows)
    tool_row = {
        "schema": "pokechamp-langgraph-tool-resolution-v1",
        "battle_tag": "battle-1",
        "turn": 5,
        "decision_index": 0,
        "tool_call": {
            "id": "call-damage-1",
            "tool": "calculate_damage",
            "args": {"move_name": "earthquake"},
        },
        "tool_result": '{"damage": 42}',
        "disposition": "executed",
        "counts_toward_budget": True,
    }
    _write_jsonl(tool_path, [tool_row])
    envelope["artifacts"]["langgraph_llm_log"] = _descriptor(llm_path)
    envelope["artifacts"]["langgraph_tool_log"] = _descriptor(tool_path)
    paths.result_path.write_text(json.dumps(envelope), encoding="utf-8")

    artifact = runner.read_result(paths.result_path, assignment)
    assert artifact.battle_tag == "battle-1"
    knowledge = artifact.gameplay_knowledge_context
    assert knowledge["schema"] == "pokechamp-author-gameplay-knowledge-v1"
    assert knowledge["preview"]["user_prompt"].startswith("Your Team")
    trace = next(
        row
        for row in knowledge["decision_traces"]
        if row["segment_id"] == "battle-1:5:0"
    )
    assert trace["prompt_checkpoints"][0]["user_prompt"] == "Public battle state."
    assert trace["model_calls"][0]["tool_calls"][0]["name"] == "calculate_damage"
    assert trace["tool_resolutions"][0]["tool_result"] == '{"damage": 42}'
    assert trace["tool_resolutions"][0]["evidence_trust"] == {
        "authority": "legacy_unvalidated_calculation"
    }

    tool_row["tool_call"]["id"] = "call-swapped"
    _write_jsonl(tool_path, [tool_row])
    envelope["artifacts"]["langgraph_tool_log"] = _descriptor(tool_path)
    paths.result_path.write_text(json.dumps(envelope), encoding="utf-8")
    with pytest.raises(RunnerContractError, match="differs from LLM call"):
        runner.read_result(paths.result_path, assignment)


def test_damage_tool_trust_validates_opponent_to_player_direction():
    result = {
        "schema": "pokechamp-damage-calculation-v2",
        "calculation_status": "success",
        "direction_validated": True,
        "move": "gunkshot",
        "attacker": "Arbok",
        "defender": "Slowking-Galar",
        "attacker_side": "opponent",
        "defender_side": "player",
        "move_knowledge": "predicted_opponent_move",
        "evidence_role": "advisory_scenario",
        "scenario_assumptions": ["opponent_move_unrevealed"],
    }
    row = {
        "disposition": "executed",
        "tool_call": {
            "tool": "calculate_damage",
            "args": {
                "move_name": "gunkshot",
                "attacker_side": "opponent",
                "source_species": "arbok",
                "target_species": "slowkinggalar",
            },
        },
        "tool_result": json.dumps(result),
    }

    trust = SubprocessBattleRunner._classify_tool_resolution(row)

    assert trust == {
        "authority": "validated_calculation",
        "attacker_side": "opponent",
        "defender_side": "player",
        "move_knowledge": "predicted_opponent_move",
        "scenario_role": "advisory_scenario",
        "scenario_assumptions": ["opponent_move_unrevealed"],
    }


def test_damage_tool_trust_rejects_inverted_result():
    result = {
        "schema": "pokechamp-damage-calculation-v2",
        "calculation_status": "success",
        "direction_validated": True,
        "move": "gunkshot",
        "attacker": "Slowking-Galar",
        "defender": "Arbok",
        "attacker_side": "player",
        "defender_side": "opponent",
        "move_knowledge": "known_player_move",
        "evidence_role": "computed_current_state",
        "scenario_assumptions": [],
    }
    row = {
        "disposition": "executed",
        "tool_call": {
            "tool": "calculate_damage",
            "args": {
                "move_name": "gunkshot",
                "attacker_side": "opponent",
                "source_species": "arbok",
                "target_species": "slowkinggalar",
            },
        },
        "tool_result": json.dumps(result),
    }

    with pytest.raises(RunnerContractError, match="direction mismatch"):
        SubprocessBattleRunner._classify_tool_resolution(row)


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("backend", "ollama/glm-5.1", "gameplay configuration mismatch"),
        ("llm_endpoint_mode", "direct_api", "LLM endpoint mismatch"),
    ],
)
def test_hydrator_rejects_nonlocal_llm_contract(tmp_path, field, value, match):
    parent, assignment, paths, runner = _fixture(tmp_path)
    envelope, _rows, _terminals = _envelope(tmp_path, parent, assignment, paths)
    envelope["config"][field] = value
    paths.result_path.write_text(json.dumps(envelope), encoding="utf-8")

    with pytest.raises(RunnerContractError, match=match):
        runner.read_result(paths.result_path, assignment)


@pytest.mark.parametrize(
    ("mutation", "match"),
    [
        ("missing_llm", "was not durably recorded"),
        ("provider", "provider telemetry mismatch"),
        ("raw_action", "raw action telemetry is missing"),
        ("raw_action_mismatch", "differs from proposed/raw action"),
        ("missing_proposed", "differs from proposed/raw action"),
        ("action_response", "selected action source is absent"),
        ("source_whitespace", "selected action source is absent"),
    ],
)
def test_hydrator_rejects_incomplete_original_prompt_action_telemetry(
    tmp_path, mutation, match
):
    parent, assignment, paths, runner = _fixture(tmp_path)
    envelope, rows, _terminals = _envelope(tmp_path, parent, assignment, paths)
    llm_path = paths.log_dir / "langgraph_llm_log.jsonl"
    if mutation == "missing_llm":
        llm_path.unlink()
        envelope["artifacts"]["langgraph_llm_log"] = _absent_descriptor(llm_path)
    elif mutation in {
        "raw_action",
        "raw_action_mismatch",
        "missing_proposed",
        "source_whitespace",
    }:
        if mutation == "raw_action":
            rows[0].pop("raw_action")
        elif mutation == "raw_action_mismatch":
            rows[0]["raw_action"] = {"move": "protect"}
        elif mutation == "missing_proposed":
            rows[0].pop("proposed_action_id")
        else:
            rows[0]["action_source_response"] += " "
        decisions_path = paths.log_dir / "memory/decisions.jsonl"
        _write_jsonl(decisions_path, rows)
        envelope["artifacts"]["decisions_jsonl"] = _descriptor(decisions_path)
    else:
        llm_rows = [json.loads(llm_path.read_text(encoding="utf-8"))]
        if mutation == "provider":
            llm_rows[0]["provider_metadata"]["endpoint_mode"] = "direct_api"
        else:
            llm_rows[0]["llm_response"] = '{"move":"protect"}'
        _write_jsonl(llm_path, llm_rows)
        envelope["artifacts"]["langgraph_llm_log"] = _descriptor(llm_path)
    paths.result_path.write_text(json.dumps(envelope), encoding="utf-8")

    with pytest.raises(RunnerContractError, match=match):
        runner.read_result(paths.result_path, assignment)


def test_hydrator_requires_complete_local_preview_before_postrun(tmp_path):
    parent, assignment, paths, runner = _fixture(tmp_path)
    envelope, _rows, _terminals = _envelope(tmp_path, parent, assignment, paths)
    preview_path = paths.log_dir / "preview_llm_log.jsonl"
    assert runner.read_result(paths.result_path, assignment).battle_tag == "battle-1"

    preview_row = json.loads(preview_path.read_text(encoding="utf-8"))
    preview_row["attempt_usage"][0]["endpoint_mode"] = "direct_api"
    _write_jsonl(preview_path, [preview_row])
    envelope["battle"]["preview_retry"]["attempt_usage"] = preview_row["attempt_usage"]
    envelope["artifacts"]["preview_llm_log"] = _descriptor(preview_path)
    paths.result_path.write_text(json.dumps(envelope), encoding="utf-8")
    with pytest.raises(RunnerContractError, match="preview provider telemetry"):
        runner.read_result(paths.result_path, assignment)


@pytest.mark.parametrize(
    ("mutation", "match"),
    [
        ("marker", "preview-memory marker"),
        ("prompt_hash", "prompt hash cross-check"),
        ("order", "final order cross-check"),
        ("derived_critic", "lead action is absent"),
        ("hits", "memory context cross-check"),
    ],
)
def test_hydrator_rejects_preview_memory_contract_mismatch(tmp_path, mutation, match):
    parent, assignment, paths, runner = _fixture(tmp_path)
    envelope, _rows, _terminals = _envelope(tmp_path, parent, assignment, paths)
    if mutation == "marker":
        envelope["config"]["preview_memory_enabled"] = False
    else:
        preview_path = paths.log_dir / "preview_llm_log.jsonl"
        preview_row = json.loads(preview_path.read_text(encoding="utf-8"))
        if mutation == "prompt_hash":
            preview_row["memory_decision"]["prompt_hash"] = "0" * 64
        elif mutation == "order":
            preview_row["order"] = "213456"
            preview_row["response"] = '{"team_order":"213456"}'
        elif mutation == "derived_critic":
            preview_row["critic"] = {
                "applied": True,
                "revised_order": "123456",
                "critic_response": '{"revised_order":"123456"}',
            }
        else:
            preview_row["memory_decision"]["memory_telemetry"]["l5_skill_count"] = 1
        _write_jsonl(preview_path, [preview_row])
        envelope["artifacts"]["preview_llm_log"] = _descriptor(preview_path)
    paths.result_path.write_text(json.dumps(envelope), encoding="utf-8")

    with pytest.raises(RunnerContractError, match=match):
        runner.read_result(paths.result_path, assignment)


@pytest.mark.parametrize(
    "mutation,match",
    [
        ("other_tag", "another battle"),
        ("duplicate", "duplicate decision"),
        ("count", "cardinality"),
        ("terminal_format", "terminal battle format"),
        ("string_ids", "array of nonempty strings"),
        ("string_count", "must be an integer"),
    ],
)
def test_hydrator_rejects_tag_duplicate_count_and_terminal_format(
    tmp_path, mutation, match
):
    parent, assignment, paths, runner = _fixture(tmp_path)
    envelope, rows, terminals = _envelope(tmp_path, parent, assignment, paths)
    if mutation == "other_tag":
        rows.append({**rows[0], "battle_tag": "battle-other", "decision_index": 1})
    elif mutation == "duplicate":
        rows.append(dict(rows[0]))
    elif mutation == "count":
        envelope["battle"]["memory"]["memory_decisions_total"] = 3
    elif mutation == "terminal_format":
        terminals[0] = {
            **terminals[0],
            "battle_format": "",
            "snapshot": {**terminals[0]["snapshot"], "battle_format": ""},
        }
    elif mutation == "string_ids":
        rows[0]["retrieved_skill_ids"] = "probation-1"
    else:
        envelope["battle"]["memory"]["memory_decisions_total"] = "1"
    decisions_path = paths.log_dir / "memory/decisions.jsonl"
    terminal_path = paths.log_dir / "memory/terminal.jsonl"
    _write_jsonl(decisions_path, rows)
    _write_jsonl(terminal_path, terminals)
    envelope["artifacts"]["decisions_jsonl"] = _descriptor(decisions_path)
    envelope["artifacts"]["terminal_jsonl"] = _descriptor(terminal_path)
    if mutation not in {"count", "string_count"}:
        envelope["battle"]["memory"]["memory_decisions_total"] = len(rows)
    paths.result_path.write_text(json.dumps(envelope), encoding="utf-8")

    with pytest.raises(RunnerContractError, match=match):
        runner.read_result(paths.result_path, assignment)


def test_hydrator_rejects_descriptor_tamper_path_escape_and_config_resume(
    tmp_path,
):
    parent, assignment, paths, runner = _fixture(tmp_path)
    envelope, _rows, _terminals = _envelope(tmp_path, parent, assignment, paths)

    envelope["artifacts"]["decisions_jsonl"]["sha256"] = "0" * 64
    paths.result_path.write_text(json.dumps(envelope), encoding="utf-8")
    with pytest.raises(RunnerContractError, match="digest mismatch"):
        runner.read_result(paths.result_path, assignment)

    outside = tmp_path / "outside.jsonl"
    outside.write_text("{}\n", encoding="utf-8")
    envelope["artifacts"]["decisions_jsonl"] = _descriptor(outside)
    paths.result_path.write_text(json.dumps(envelope), encoding="utf-8")
    with pytest.raises(RunnerContractError, match="escapes"):
        runner.read_result(paths.result_path, assignment)

    envelope, _rows, _terminals = _envelope(tmp_path, parent, assignment, paths)
    envelope["config"]["backend"] = "gemini-2.5-flash"
    envelope["provenance"]["model"] = "gemini-2.5-flash"
    paths.result_path.write_text(json.dumps(envelope), encoding="utf-8")
    with pytest.raises(RunnerContractError, match="gameplay configuration"):
        runner.read_result(paths.result_path, assignment)


def test_lifecycle_assignment_mismatch_is_fatal(tmp_path):
    _parent, assignment, paths, runner = _fixture(tmp_path)
    _write_jsonl(
        paths.lifecycle_path,
        [{"event_type": "battle_started", "assignment_id": "wrong"}],
    )
    with pytest.raises(RunnerContractError, match="lifecycle assignment"):
        runner.battle_started(paths.lifecycle_path, assignment)


def test_subprocess_runner_rejects_non_envelope_result(tmp_path):
    _parent, assignment, paths, runner = _fixture(tmp_path)
    paths.result_path.parent.mkdir(parents=True, exist_ok=True)
    paths.result_path.write_text(
        json.dumps(
            {
                "assignment_id": assignment.assignment_id,
                "battle_tag": "battle-1",
                "battle_format": "gen9ou",
                "outcome": "win",
                "turns": 1,
                "decision_count": 1,
                "decision_segments": [{}],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(RunnerContractError, match="evolution envelope"):
        runner.read_result(paths.result_path, assignment)
