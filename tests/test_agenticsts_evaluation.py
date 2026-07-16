import copy
import hashlib
import json
from types import SimpleNamespace

import pytest

from pokechamp.memory.evaluation import (
    EvolutionAnalysisError,
    analyze_agenticsts_evolution,
    build_agenticsts_schedule,
    exact_mcnemar_p,
    normalize_runner_result,
    two_way_cluster_bootstrap,
    validate_schedule,
)
from pokechamp.memory.models import BattleMemorySnapshot
from pokechamp.memory import build_preview_memory_snapshot, build_provenance
from pokechamp.memory.evolution.artifacts import (
    canonical_json_bytes,
    sha256_bytes,
    sha256_file,
)
from pokechamp.memory.splits import TeamRecord, build_v3_manifest
from scripts.exp.analyze_agenticsts_evolution import load_analysis_contract
from tests.memory_helpers import make_decision_row, make_snapshot


ZERO_HARD_FIELDS = {
    "hidden_leak_count": 0,
    "store_mutation_count": 0,
    "team_mismatch_count": 0,
    "memory_failopen_count": 0,
    "token_ceiling_violations": 0,
    "postrun_failures": 0,
    "hard_harm_count": 0,
    "protected_split_violations": 0,
    "public_validation_failures": 0,
    "mechanics_validation_failures": 0,
    "prompt_telemetry_failures": 0,
}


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


def _digest(value):
    return "sha256:" + f"{value:064x}"


def _descriptor(path):
    raw = path.read_bytes()
    return {
        "path": str(path.resolve()),
        "exists": True,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw),
    }


def _absent_descriptor(path):
    return {
        "path": str(path.resolve()),
        "exists": False,
        "sha256": None,
        "bytes": 0,
    }


def _manifest(split, count, offset):
    player = []
    opponent = []
    for position in range(count):
        for role_offset, target in ((0, player), (10_000, opponent)):
            index = offset + role_offset + position
            target.append(
                TeamRecord(
                    pool_index=index,
                    path=f"team_{index}.gen9ou_team",
                    file_sha256=_digest(20_000 + index),
                    packed_sha256=_digest(40_000 + index),
                    dynamic_score=float(position),
                    dynamic_detail={},
                    packed_team=f"packed-{index}",
                    quintile=position % 5 + 1,
                )
            )
    return build_v3_manifest(
        split=split,
        allocation={"player": player, "opponent": opponent},
        battle_format="gen9ou",
        set_name="modern_replays",
        dataset_revision="v3",
        pool_size=25_192,
        pool_ledger_sha256=_digest(1),
        protected_ledger_sha256=_digest(2),
    )


def _schedule():
    return build_agenticsts_schedule(
        _manifest("train", 30, 0),
        _manifest("dev", 5, 100),
        _manifest("holdout", 30, 200),
    )


def _canonical_digest(value):
    raw = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _analysis_contract_files(tmp_path):
    results_path = tmp_path / "results.normalized.jsonl"
    schedule_path = tmp_path / "schedule.json"
    protocol_path = tmp_path / "protocol.json"
    complete_path = tmp_path / "complete.json"
    results_path.write_text("{}\n", encoding="utf-8")
    schedule = _schedule()
    schedule_path.write_text(json.dumps(schedule) + "\n", encoding="utf-8")
    protocol = {
        "schema": "pokechamp-agenticsts-protocol-v1",
        "immutable": True,
        "schedule_sha256": _canonical_digest(schedule),
        "schedule_file_sha256": hashlib.sha256(schedule_path.read_bytes()).hexdigest(),
        "schedule_path": str(schedule_path.resolve()),
        "schedule_total_jobs": 326,
        "p0_hash": _digest(700),
    }
    protocol_path.write_text(json.dumps(protocol) + "\n", encoding="utf-8")
    complete = {
        "schema": "pokechamp-agenticsts-protocol-complete-v1",
        "status": "complete",
        "protocol_sha256": _canonical_digest(protocol),
        "normalized_results": str(results_path.resolve()),
        "normalized_results_sha256": hashlib.sha256(
            results_path.read_bytes()
        ).hexdigest(),
        "completed_jobs": 326,
        "live_battles": 326,
        "live_processes": 317,
        "snapshot_refs": {
            "P0": _digest(700),
            "lineage-1:S30": _digest(701),
            "lineage-2:S30": _digest(702),
            "lineage-3:S30": _digest(703),
        },
    }
    complete_path.write_text(json.dumps(complete) + "\n", encoding="utf-8")
    return results_path, schedule_path, complete_path, protocol_path


def _holdout_rows(*, m1="loss", m4="win"):
    rows = []
    for lineage in (1, 2, 3):
        for matchup in range(30):
            for arm, outcome in (("M1", m1), ("M4", m4)):
                snapshot = _digest(500 if arm == "M1" else 500 + lineage)
                rows.append(
                    {
                        "phase": "holdout",
                        "lineage": lineage,
                        "matchup_id": f"matchup-{matchup:02d}",
                        "arm": arm,
                        "outcome": outcome,
                        "finished": True,
                        "prompt_tokens": 1000 if arm == "M1" else 1020,
                        "completion_tokens": 100,
                        "llm_calls": 10,
                        "elapsed_seconds": 100 if arm == "M1" else 105,
                        "json_parse_failures": 0,
                        "action_fallbacks": 0,
                        "memory_snapshot_hash": snapshot,
                        "preview_memory_enabled": True,
                        "memory_store_hash_start": _digest(800 + lineage),
                        "memory_store_hash_end": _digest(800 + lineage),
                        "surviving_pokemon": 1 if arm == "M1" else 2,
                        "turns": 15,
                        **ZERO_HARD_FIELDS,
                    }
                )
    return rows


def _runner_envelope(job, tmp_path):
    snapshot_hash = _digest(900 + (job.get("lineage") or 0))
    store_hash = _digest(950 + (job.get("lineage") or 0))
    battle_tag = "battle-agenticsts-1"
    memory_dir = tmp_path / "battle" / "memory"
    memory_dir.mkdir(parents=True, exist_ok=True)
    decisions_path = memory_dir / "decisions.jsonl"
    terminal_path = memory_dir / "terminal.jsonl"
    llm_path = tmp_path / "battle" / "langgraph_llm_log.jsonl"
    tool_path = tmp_path / "battle" / "langgraph_tool_log.jsonl"
    preview_path = tmp_path / "battle" / "preview_llm_log.jsonl"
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
    lead_snapshot = _lead_snapshot(battle_tag, job.get("experience_index", 0))
    lead_decision = {
        "timestamp": lead_snapshot.timestamp,
        "battle_tag": battle_tag,
        "battle_format": "gen9ou",
        "turn": 0,
        "decision_index": 0,
        "decision_type": "lead",
        "snapshot_id": lead_snapshot.snapshot_id,
        "snapshot_fingerprint": lead_snapshot.fingerprint(),
        "retrieved_skill_ids": [],
        "retrieved_episode_ids": [],
        "guide_id": None,
        "estimated_tokens": 0,
        "retrieval_latency_ms": 0.1,
        "failopen": False,
        "action_chosen": '{"lead":"dragonite"}',
        "legal_action_count": 6,
        "proposed_action_id": "lead:dragonite",
        "actual_action_id": "lead:dragonite",
        "parse_valid": True,
        "legal": True,
        "fallback_used": False,
        "fallback_reason": "",
        "prompt_hash": preview_prompt_hash,
        "raw_action": "{'lead': 'dragonite'}",
        "experience_index": job.get("experience_index", 0),
        "memory_mode": job["memory_mode"],
        "memory_layers": job["memory_layers"],
        "snapshot": lead_snapshot.to_dict(),
    }
    decision = make_decision_row(
        battle_tag,
        1,
        0,
        proposed_action_id="move:earthquake",
        actual_action_id="move:earthquake",
        parse_valid=True,
        legal=True,
        fallback_used=False,
        fallback_reason="",
        prompt_hash="a" * 64,
        raw_action={"move": "earthquake"},
    )
    public_snapshot = BattleMemorySnapshot.from_dict(decision["snapshot"])
    decision.update(
        {
            "snapshot_id": public_snapshot.snapshot_id,
            "snapshot_fingerprint": public_snapshot.fingerprint(),
            "legal_action_count": len(public_snapshot.available_actions),
            "experience_index": job.get("experience_index", 0),
            "memory_mode": job["memory_mode"],
            "memory_layers": job["memory_layers"],
            "action_source_response": '{"move":"earthquake"}',
            "action_parse_mode": "json",
        }
    )
    terminal = {
        "event_type": "terminal",
        "battle_tag": battle_tag,
        "snapshot": make_snapshot(
            snapshot_id="terminal-1", battle_tag=battle_tag, turn=12
        ).to_dict(),
        "result": {"outcome": "loss"},
    }
    decision_rows = (lead_decision, decision)
    decisions_path.write_text(
        "".join(json.dumps(row) + "\n" for row in decision_rows),
        encoding="utf-8",
    )
    terminal_path.write_text(json.dumps(terminal) + "\n", encoding="utf-8")
    llm_rows = [
        {
            "battle_tag": battle_tag,
            "turn": 1,
            "decision_index": 0,
            "llm_call_in_turn": index,
            "system_prompt": "choose a legal action",
            "user_prompt": "public battle state",
            "llm_response": ('{"move":"earthquake"}' if index == 8 else "analysis"),
            "tool_calls": None,
            "provider_metadata": {
                "provider_model": "glm-5.1",
                "endpoint_mode": "local_client",
            },
        }
        for index in range(1, 9)
    ]
    llm_path.write_text(
        "".join(json.dumps(row) + "\n" for row in llm_rows), encoding="utf-8"
    )
    preview_path.write_text(
        json.dumps(
            {
                "battle_tag": battle_tag,
                "status": "llm_ok",
                "order": "123456",
                "response": '{"team_order":"123456"}',
                "system_prompt": preview_system_prompt,
                "user_prompt": preview_user_prompt,
                "memory_decision": {
                    "snapshot_id": lead_snapshot.snapshot_id,
                    "snapshot_fingerprint": lead_snapshot.fingerprint(),
                    "decision_type": "lead",
                    "prompt_hash": preview_prompt_hash,
                    "proposed_action_id": "lead:dragonite",
                    "actual_action_id": "lead:dragonite",
                    "legal_action_ids": list(lead_snapshot.available_actions),
                    "memory_telemetry": {
                        "snapshot_id": lead_snapshot.snapshot_id,
                        "decision_type": "lead",
                        "estimated_tokens": 0,
                        "retrieved_estimated_tokens": 0,
                        "retrieval_latency_ms": 0.1,
                        "failopen": False,
                        "mode": job["memory_mode"],
                        "layers": job["memory_layers"],
                        "injected": job["memory_mode"] == "read_only",
                        "l4_episode_count": 0,
                        "l5_skill_count": 0,
                        "guide_hit": False,
                        "skill_ids": [],
                        "episode_ids": [],
                        "guide_id": None,
                    },
                },
                "attempt_count": 2,
                "attempt_usage": [
                    {
                        "attempt": 1,
                        "prompt_tokens": 20,
                        "completion_tokens": 0,
                        "response_empty": True,
                        "error_type": None,
                        "provider_model": "glm-5.1",
                        "endpoint_mode": "local_client",
                    },
                    {
                        "attempt": 2,
                        "prompt_tokens": 20,
                        "completion_tokens": 10,
                        "response_empty": False,
                        "error_type": None,
                        "provider_model": "glm-5.1",
                        "endpoint_mode": "local_client",
                    },
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    return {
        "schema": "pokechamp-evolution-battle-result-v1",
        "assignment_id": job["job_id"],
        "committed_at": "2026-07-14T00:00:00+00:00",
        "config": {
            "algorithm": "react",
            "backend": "ollama/glm-5.1:cloud",
            "llm_endpoint_mode": "local_client",
            "battle_format": "gen9ou",
            "seed": job["lineage_seed"],
            "team_offset": job["matchup_index"],
            "memory_mode": job["memory_mode"],
            "memory_layers": job["memory_layers"],
            "memory_snapshot": snapshot_hash,
            "memory_snapshot_hash": snapshot_hash,
            "memory_store_hash_start": store_hash,
            "memory_experience_index": job.get("experience_index", 0),
            "enable_llm_lead_selection": True,
            "preview_memory_enabled": True,
        },
        "battle": {
            "battle_index": 0,
            "battle_tag": battle_tag,
            "outcome": "loss",
            "tied": False,
            "finished": True,
            "won": 0,
            "turns": 12,
            "own_survivors": 0,
            "opponent_survivors": 2,
            "survivor_difference": -2,
            "prompt_tokens": 1000,
            "completion_tokens": 100,
            "in_turn_prompt_tokens": 960,
            "in_turn_completion_tokens": 90,
            "preview_prompt_tokens": 40,
            "preview_completion_tokens": 10,
            "preview_usage_complete": True,
            "token_accounting_verified": True,
            "llm_calls": 8,
            "json_parse_failures": 0,
            "action_fallbacks": 0,
            "memory_retrieval_errors": 0,
            "memory_telemetry_errors": 0,
            "elapsed_seconds": 60.0,
            "player_team_idx": job["player_team_idx"],
            "opponent_team_idx": job["opponent_team_idx"],
            "memory": {
                "memory_decisions_total": 2,
                "memory_failopen_count": 0,
                "token_ceiling_violations": 0,
                "memory_l4_hit_rate": 0.5,
                "memory_l5_hit_rate": 0.25,
            },
            "memory_snapshot_hash": snapshot_hash,
            "memory_store_hash_start": store_hash,
            "memory_store_hash_end": store_hash,
            "memory_store_mutated": False,
            "memory_store_verification_error": None,
            "terminal_telemetry_recorded": True,
            "preview_status": "llm_ok",
            "preview_retry": {
                "attempt_count": 2,
                "retry_count": 1,
                "attempt_usage": [
                    {
                        "attempt": 1,
                        "prompt_tokens": 20,
                        "completion_tokens": 0,
                        "response_empty": True,
                        "error_type": None,
                        "provider_model": "glm-5.1",
                        "endpoint_mode": "local_client",
                    },
                    {
                        "attempt": 2,
                        "prompt_tokens": 20,
                        "completion_tokens": 10,
                        "response_empty": False,
                        "error_type": None,
                        "provider_model": "glm-5.1",
                        "endpoint_mode": "local_client",
                    },
                ],
            },
            "expected_player_team_fingerprint": job["player_packed_sha256"],
            "actual_player_team_fingerprint": job["player_packed_sha256"],
            "expected_opponent_team_fingerprint": job["opponent_packed_sha256"],
            "actual_opponent_team_fingerprint": job["opponent_packed_sha256"],
            "player_team_rejections": 0,
            "opponent_team_rejections": 0,
            "team_integrity_verified": True,
        },
        "artifacts": {
            "log_dir": str((tmp_path / "battle").resolve()),
            "decisions_jsonl": _descriptor(decisions_path),
            "terminal_jsonl": _descriptor(terminal_path),
            "langgraph_llm_log": _descriptor(llm_path),
            "langgraph_tool_log": _absent_descriptor(tool_path),
            "preview_llm_log": _descriptor(preview_path),
        },
    }


def _rewrite_normalizer_action_evidence(
    job, tmp_path, envelope, *, action_id, llm_response
):
    decisions_path = tmp_path / "battle" / "memory" / "decisions.jsonl"
    decision_rows = [
        json.loads(line) for line in decisions_path.read_text().splitlines()
    ]
    decision = next(row for row in decision_rows if row["turn"] == 1)
    source = make_snapshot(
        snapshot_id="snap-1",
        battle_tag="battle-agenticsts-1",
        turn=1,
        available_actions=(action_id,),
        can_tera=action_id.endswith(":tera"),
        experience_index=job.get("experience_index", 0),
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
    decisions_path.write_text(
        "".join(json.dumps(row) + "\n" for row in decision_rows),
        encoding="utf-8",
    )
    envelope["artifacts"]["decisions_jsonl"] = _descriptor(decisions_path)

    llm_path = tmp_path / "battle" / "langgraph_llm_log.jsonl"
    llm_rows = [json.loads(line) for line in llm_path.read_text().splitlines()]
    llm_rows[-1]["llm_response"] = llm_response
    llm_path.write_text(
        "".join(json.dumps(row) + "\n" for row in llm_rows),
        encoding="utf-8",
    )
    envelope["artifacts"]["langgraph_llm_log"] = _descriptor(llm_path)


def _rewrite_normalizer_prose_action_evidence(tmp_path, envelope, *, llm_response):
    decisions_path = tmp_path / "battle" / "memory" / "decisions.jsonl"
    decision_rows = [
        json.loads(line) for line in decisions_path.read_text().splitlines()
    ]
    decision = next(row for row in decision_rows if row["turn"] == 1)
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
    decisions_path.write_text(
        "".join(json.dumps(row) + "\n" for row in decision_rows),
        encoding="utf-8",
    )
    envelope["artifacts"]["decisions_jsonl"] = _descriptor(decisions_path)

    llm_path = tmp_path / "battle" / "langgraph_llm_log.jsonl"
    llm_rows = [json.loads(line) for line in llm_path.read_text().splitlines()]
    llm_rows[-1]["llm_response"] = llm_response
    llm_path.write_text(
        "".join(json.dumps(row) + "\n" for row in llm_rows),
        encoding="utf-8",
    )
    envelope["artifacts"]["langgraph_llm_log"] = _descriptor(llm_path)
    envelope["battle"]["json_parse_failures"] = 1
    envelope["battle"]["action_fallbacks"] = 1


def _rewrite_normalizer_graph_failure(tmp_path, envelope):
    decisions_path = tmp_path / "battle" / "memory" / "decisions.jsonl"
    decision_rows = [
        json.loads(line) for line in decisions_path.read_text().splitlines()
    ]
    decision = next(row for row in decision_rows if row["turn"] == 1)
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
    decisions_path.write_text(
        "".join(json.dumps(row) + "\n" for row in decision_rows),
        encoding="utf-8",
    )
    envelope["artifacts"]["decisions_jsonl"] = _descriptor(decisions_path)

    llm_path = tmp_path / "battle" / "langgraph_llm_log.jsonl"
    llm_rows = [json.loads(line) for line in llm_path.read_text().splitlines()]
    for row in llm_rows:
        row["llm_call_status"] = "success"
    llm_rows.append(
        {
            "battle_tag": decision["battle_tag"],
            "turn": decision["turn"],
            "decision_index": decision["decision_index"],
            "llm_call_in_turn": 9,
            "llm_call_status": "error",
            "system_prompt": "choose a legal action",
            "user_prompt": "public battle state",
            "error": "provider status 500",
            "error_type": "ResponseError",
        }
    )
    llm_path.write_text(
        "".join(json.dumps(row) + "\n" for row in llm_rows),
        encoding="utf-8",
    )
    envelope["artifacts"]["langgraph_llm_log"] = _descriptor(llm_path)
    envelope["config"]["llm_call_count_semantics"] = "provider_attempts_v2"
    envelope["battle"].update(
        {
            "llm_calls": 9,
            "llm_call_count_semantics": "provider_attempts_v2",
            "json_parse_failures": 1,
            "action_fallbacks": 1,
            "graph_invocation_errors": 1,
        }
    )


def test_schedule_has_exact_budget_rotations_and_no_eval_writes():
    schedule = _schedule()
    validate_schedule(schedule)

    assert schedule["total_jobs"] == 326
    assert schedule["counts"] == {
        "reliability": 11,
        "train": 90,
        "dev": 45,
        "holdout": 180,
    }
    assert not any(
        job["writes_store"]
        for job in schedule["jobs"]
        if job["phase"] in {"dev", "holdout"}
    )
    assert all(
        job["memory_layers"] == "both" for job in schedule["jobs"] if job["arm"] == "M0"
    )
    assert all(
        job["experience_index"] == 0
        for job in schedule["jobs"]
        if job["phase"] == "reliability"
    )
    assert all(
        job["experience_index"] == 30
        for job in schedule["jobs"]
        if job["phase"] in {"dev", "holdout"}
    )
    for lineage, rotation in ((1, 0), (2, 10), (3, 20)):
        jobs = [
            job
            for job in schedule["jobs"]
            if job["phase"] == "train" and job["lineage"] == lineage
        ]
        assert jobs[0]["matchup_index"] == rotation
        assert jobs[-1]["child_snapshot"] == f"lineage-{lineage}:S30"
    holdout_arms = {
        lineage: [
            job["arm"]
            for job in schedule["jobs"]
            if job["phase"] == "holdout"
            and job["lineage"] == lineage
            and job["block_position"] == 0
        ]
        for lineage in (1, 2, 3)
    }
    assert holdout_arms == {1: ["M1", "M4"], 2: ["M4", "M1"], 3: ["M1", "M4"]}


def test_analysis_contract_binds_completion_protocol_results_and_schedule(tmp_path):
    results, schedule, complete, protocol = _analysis_contract_files(tmp_path)

    contract = load_analysis_contract(
        results_path=results,
        schedule_path=schedule,
        complete_path=complete,
        protocol_path=protocol,
    )

    assert contract["p0_hash"] == f"{700:064x}"
    assert contract["s30_hashes"] == {
        1: f"{701:064x}",
        2: f"{702:064x}",
        3: f"{703:064x}",
    }
    assert contract["schedule_file_sha256"] == sha256_file(schedule)
    assert contract["schedule_sha256"] == sha256_bytes(
        canonical_json_bytes(json.loads(schedule.read_text(encoding="utf-8")))
    )

    results.write_text('{"tampered":true}\n', encoding="utf-8")
    with pytest.raises(EvolutionAnalysisError, match="normalized results digest"):
        load_analysis_contract(
            results_path=results,
            schedule_path=schedule,
            complete_path=complete,
            protocol_path=protocol,
        )


def test_analysis_contract_rejects_protocol_not_named_by_completion(tmp_path):
    results, schedule, complete, protocol = _analysis_contract_files(tmp_path)
    value = json.loads(protocol.read_text(encoding="utf-8"))
    value["p0_hash"] = _digest(999)
    protocol.write_text(json.dumps(value) + "\n", encoding="utf-8")

    with pytest.raises(EvolutionAnalysisError, match="protocol hash differs"):
        load_analysis_contract(
            results_path=results,
            schedule_path=schedule,
            complete_path=complete,
            protocol_path=protocol,
        )


def test_normalize_runner_result_joins_envelope_and_derives_hard_failures(tmp_path):
    schedule = _schedule()
    job = next(job for job in schedule["jobs"] if job["phase"] == "holdout")
    envelope = _runner_envelope(job, tmp_path)

    row = normalize_runner_result(job, envelope)

    assert row["job_id"] == job["job_id"]
    assert row["matchup_id"] == job["matchup_id"]
    assert row["memory_snapshot_ref"] == job["memory_snapshot"]
    assert row["memory_snapshot_hash"] == envelope["config"]["memory_snapshot_hash"]
    assert row["memory_store_hash_start"] == row["memory_store_hash_end"]
    assert row["memory_snapshot_hash"] != row["memory_store_hash_start"]
    assert row["memory_l4_hit_rate"] == 0.5
    assert row["in_turn_llm_calls"] == 8
    assert row["preview_llm_calls"] == 2
    assert row["llm_calls_total"] == 10
    assert row["llm_calls"] == 10
    assert row["llm_call_count_semantics"] == "legacy_graph_state_successes_v1"
    assert row["langgraph_prompt_records"] == 8
    assert row["langgraph_tool_records"] == 0
    assert row["preview_prompt_records"] == 1
    assert row["nondeterministic_decisions"] == 2
    assert row["preview_memory_enabled"] is True
    assert row["postrun_audit_complete"] is True
    assert {field: row[field] for field in ZERO_HARD_FIELDS} == ZERO_HARD_FIELDS

    mismatch = copy.deepcopy(envelope)
    mismatch["battle"]["actual_player_team_fingerprint"] = _digest(9999)
    mismatch["battle"]["team_integrity_verified"] = False
    mismatch_row = normalize_runner_result(job, mismatch)
    assert mismatch_row["team_mismatch_count"] == 1
    assert mismatch_row["protected_split_violations"] == 1

    wrong_mode = copy.deepcopy(envelope)
    wrong_mode["config"]["memory_mode"] = "shadow"
    with pytest.raises(EvolutionAnalysisError, match="memory_mode"):
        normalize_runner_result(job, wrong_mode)

    wrong_backend = copy.deepcopy(envelope)
    wrong_backend["config"]["backend"] = "ollama/glm-5.1"
    with pytest.raises(EvolutionAnalysisError, match="runner backend"):
        normalize_runner_result(job, wrong_backend)

    direct_endpoint = copy.deepcopy(envelope)
    direct_endpoint["config"]["llm_endpoint_mode"] = "direct_api"
    with pytest.raises(EvolutionAnalysisError, match="runner LLM endpoint"):
        normalize_runner_result(job, direct_endpoint)

    missing_preview_marker = copy.deepcopy(envelope)
    missing_preview_marker["config"]["preview_memory_enabled"] = False
    with pytest.raises(EvolutionAnalysisError, match="preview-memory marker"):
        normalize_runner_result(job, missing_preview_marker)

    bad_descriptor = copy.deepcopy(envelope)
    bad_descriptor["artifacts"]["decisions_jsonl"]["sha256"] = "0" * 64
    with pytest.raises(EvolutionAnalysisError, match="digest mismatch"):
        normalize_runner_result(job, bad_descriptor)

    bad_prompt_descriptor = copy.deepcopy(envelope)
    bad_prompt_descriptor["artifacts"]["langgraph_llm_log"]["sha256"] = "0" * 64
    with pytest.raises(EvolutionAnalysisError, match="digest mismatch"):
        normalize_runner_result(job, bad_prompt_descriptor)

    bad_token_accounting = copy.deepcopy(envelope)
    bad_token_accounting["battle"]["token_accounting_verified"] = False
    bad_token_row = normalize_runner_result(job, bad_token_accounting)
    assert bad_token_row["prompt_telemetry_failures"] > 0

    llm_path = tmp_path / "battle" / "langgraph_llm_log.jsonl"
    original_llm_telemetry = llm_path.read_text(encoding="utf-8")
    direct_provider = copy.deepcopy(envelope)
    direct_provider_rows = [
        json.loads(line) for line in original_llm_telemetry.splitlines()
    ]
    direct_provider_rows[0]["provider_metadata"] = {
        "provider_model": "glm-5.1:cloud",
        "endpoint_mode": "cloud",
    }
    llm_path.write_text(
        "".join(json.dumps(item) + "\n" for item in direct_provider_rows),
        encoding="utf-8",
    )
    direct_provider["artifacts"]["langgraph_llm_log"] = _descriptor(llm_path)
    direct_provider_row = normalize_runner_result(job, direct_provider)
    assert direct_provider_row["prompt_telemetry_failures"] > 0
    llm_path.write_text(original_llm_telemetry, encoding="utf-8")

    shadow_ceiling = copy.deepcopy(envelope)
    shadow_ceiling["battle"]["memory"]["token_ceiling_violations"] = 1
    shadow_ceiling_row = normalize_runner_result(job, shadow_ceiling)
    assert shadow_ceiling_row["token_ceiling_violations"] == 1

    prompt_mismatch = copy.deepcopy(envelope)
    llm_rows = [json.loads(line) for line in llm_path.read_text().splitlines()]
    llm_rows[0]["decision_index"] = 99
    llm_path.write_text(
        "".join(json.dumps(item) + "\n" for item in llm_rows), encoding="utf-8"
    )
    prompt_mismatch["artifacts"]["langgraph_llm_log"] = _descriptor(llm_path)
    failed_prompt_row = normalize_runner_result(job, prompt_mismatch)
    assert failed_prompt_row["prompt_telemetry_failures"] > 0


def test_normalizer_accepts_exact_semantic_tera_action_response(tmp_path):
    schedule = _schedule()
    job = next(job for job in schedule["jobs"] if job["phase"] == "holdout")
    envelope = _runner_envelope(job, tmp_path)
    _rewrite_normalizer_action_evidence(
        job,
        tmp_path,
        envelope,
        action_id="move:terablast:tera",
        llm_response='{"terastallize":"terablast"}',
    )

    row = normalize_runner_result(job, envelope)

    assert row["prompt_telemetry_failures"] == 0


def test_normalizer_accepts_runtime_move_from_composite_action_response(tmp_path):
    schedule = _schedule()
    job = next(job for job in schedule["jobs"] if job["phase"] == "holdout")
    envelope = _runner_envelope(job, tmp_path)
    _rewrite_normalizer_action_evidence(
        job,
        tmp_path,
        envelope,
        action_id="move:uturn",
        llm_response='{"move":"uturn","switch":"greattusk"}',
    )

    row = normalize_runner_result(job, envelope)

    assert row["prompt_telemetry_failures"] == 0


def test_normalizer_accepts_exact_prose_action_fallback(tmp_path):
    schedule = _schedule()
    job = next(job for job in schedule["jobs"] if job["phase"] == "holdout")
    envelope = _runner_envelope(job, tmp_path)
    response = "Recommendation:\nUse earthquake now."
    _rewrite_normalizer_prose_action_evidence(
        tmp_path,
        envelope,
        llm_response=response,
    )

    row = normalize_runner_result(job, envelope)

    assert row["prompt_telemetry_failures"] == 0


def test_normalizer_accepts_provider_error_bound_to_graph_fallback(tmp_path):
    schedule = _schedule()
    job = next(job for job in schedule["jobs"] if job["phase"] == "holdout")
    envelope = _runner_envelope(job, tmp_path)
    _rewrite_normalizer_graph_failure(tmp_path, envelope)

    row = normalize_runner_result(job, envelope)

    assert row["prompt_telemetry_failures"] == 0
    assert row["in_turn_llm_calls"] == 9
    assert row["langgraph_prompt_records"] == 9
    assert row["llm_call_count_semantics"] == "provider_attempts_v2"


def test_normalizer_requires_exact_prose_source_match(tmp_path):
    schedule = _schedule()
    job = next(job for job in schedule["jobs"] if job["phase"] == "holdout")
    envelope = _runner_envelope(job, tmp_path)
    response = "Recommendation:\nUse earthquake now."
    _rewrite_normalizer_prose_action_evidence(
        tmp_path,
        envelope,
        llm_response=response,
    )
    decisions_path = tmp_path / "battle" / "memory" / "decisions.jsonl"
    decisions = [json.loads(line) for line in decisions_path.read_text().splitlines()]
    next(row for row in decisions if row["turn"] == 1)["action_source_response"] += " "
    decisions_path.write_text(
        "".join(json.dumps(row) + "\n" for row in decisions),
        encoding="utf-8",
    )
    envelope["artifacts"]["decisions_jsonl"] = _descriptor(decisions_path)

    row = normalize_runner_result(job, envelope)

    assert row["prompt_telemetry_failures"] > 0


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("raw_action", {"move": "earthquake"}),
        ("action_chosen", '{"move":"earthquake"}'),
    ),
)
def test_normalizer_rejects_prose_fallback_with_proposal(tmp_path, field, value):
    schedule = _schedule()
    job = next(job for job in schedule["jobs"] if job["phase"] == "holdout")
    envelope = _runner_envelope(job, tmp_path)
    _rewrite_normalizer_prose_action_evidence(
        tmp_path,
        envelope,
        llm_response="Recommendation:\nUse earthquake now.",
    )
    decisions_path = tmp_path / "battle" / "memory" / "decisions.jsonl"
    decisions = [json.loads(line) for line in decisions_path.read_text().splitlines()]
    next(row for row in decisions if row["turn"] == 1)[field] = value
    decisions_path.write_text(
        "".join(json.dumps(row) + "\n" for row in decisions),
        encoding="utf-8",
    )
    envelope["artifacts"]["decisions_jsonl"] = _descriptor(decisions_path)

    with pytest.raises(EvolutionAnalysisError, match="prose fallback fields"):
        normalize_runner_result(job, envelope)


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("json_parse_failures", 1),
        ("action_fallbacks", 1),
        ("json_parse_failures", -1),
        ("action_fallbacks", None),
    ),
)
def test_normalizer_audits_battle_fallback_counter_mismatch(tmp_path, field, value):
    schedule = _schedule()
    job = next(job for job in schedule["jobs"] if job["phase"] == "holdout")
    envelope = _runner_envelope(job, tmp_path)
    if value is None:
        envelope["battle"].pop(field)
    else:
        envelope["battle"][field] = value

    row = normalize_runner_result(job, envelope)

    assert row["prompt_telemetry_failures"] > 0


@pytest.mark.parametrize(
    "mutation", ("raw_action_mismatch", "missing_proposed", "source_mismatch")
)
def test_normalizer_closes_raw_action_provenance_chain(tmp_path, mutation):
    schedule = _schedule()
    job = next(job for job in schedule["jobs"] if job["phase"] == "holdout")
    envelope = _runner_envelope(job, tmp_path)
    decisions_path = tmp_path / "battle" / "memory" / "decisions.jsonl"
    decisions = [json.loads(line) for line in decisions_path.read_text().splitlines()]
    decision = next(row for row in decisions if row["turn"] == 1)
    if mutation == "raw_action_mismatch":
        decision["raw_action"] = {"move": "protect"}
    elif mutation == "missing_proposed":
        decision.pop("proposed_action_id")
    else:
        decision["action_source_response"] += " "
    decisions_path.write_text(
        "".join(json.dumps(row) + "\n" for row in decisions),
        encoding="utf-8",
    )
    envelope["artifacts"]["decisions_jsonl"] = _descriptor(decisions_path)

    if mutation == "missing_proposed":
        with pytest.raises(EvolutionAnalysisError, match="parse validity"):
            normalize_runner_result(job, envelope)
        return
    row = normalize_runner_result(job, envelope)

    assert row["prompt_telemetry_failures"] > 0


@pytest.mark.parametrize(
    "llm_response",
    (
        '{"move":"terablast"}',
        '{"dynamax":"terablast"}',
        '{"terastallize":"protect"}',
    ),
)
def test_normalizer_rejects_tera_modifier_conflict_or_absence(tmp_path, llm_response):
    schedule = _schedule()
    job = next(job for job in schedule["jobs"] if job["phase"] == "holdout")
    envelope = _runner_envelope(job, tmp_path)
    _rewrite_normalizer_action_evidence(
        job,
        tmp_path,
        envelope,
        action_id="move:terablast:tera",
        llm_response=llm_response,
    )

    row = normalize_runner_result(job, envelope)

    assert row["prompt_telemetry_failures"] > 0


def test_normalizer_accepts_hyphenated_preview_order(tmp_path):
    schedule = _schedule()
    job = next(job for job in schedule["jobs"] if job["phase"] == "holdout")
    envelope = _runner_envelope(job, tmp_path)
    preview_path = tmp_path / "battle" / "preview_llm_log.jsonl"
    preview = json.loads(preview_path.read_text(encoding="utf-8"))
    preview["response"] = '{"team_order":"1-2-3-4-5-6"}'
    preview_path.write_text(json.dumps(preview) + "\n", encoding="utf-8")
    envelope["artifacts"]["preview_llm_log"] = _descriptor(preview_path)

    row = normalize_runner_result(job, envelope)

    assert row["prompt_telemetry_failures"] == 0


@pytest.mark.parametrize(
    ("derived_order", "response"),
    (
        ("123456", '{"my_plan":"Lead Dragonite."}'),
        ("132456", '{"team_order":"1-2-3-4-5-6"}'),
    ),
)
def test_normalizer_rejects_unsupported_or_tampered_preview_order(
    tmp_path, derived_order, response
):
    schedule = _schedule()
    job = next(job for job in schedule["jobs"] if job["phase"] == "holdout")
    envelope = _runner_envelope(job, tmp_path)
    preview_path = tmp_path / "battle" / "preview_llm_log.jsonl"
    preview = json.loads(preview_path.read_text(encoding="utf-8"))
    preview["order"] = derived_order
    preview["response"] = response
    preview_path.write_text(json.dumps(preview) + "\n", encoding="utf-8")
    envelope["artifacts"]["preview_llm_log"] = _descriptor(preview_path)

    row = normalize_runner_result(job, envelope)

    assert row["prompt_telemetry_failures"] > 0


@pytest.mark.parametrize("mutation", ["prompt_hash", "order", "derived_critic", "hits"])
def test_normalize_runner_result_crosschecks_preview_memory_decision(
    tmp_path, mutation
):
    schedule = _schedule()
    job = next(job for job in schedule["jobs"] if job["phase"] == "holdout")
    envelope = _runner_envelope(job, tmp_path)
    preview_path = tmp_path / "battle" / "preview_llm_log.jsonl"
    preview = json.loads(preview_path.read_text(encoding="utf-8"))
    if mutation == "prompt_hash":
        preview["memory_decision"]["prompt_hash"] = "0" * 64
    elif mutation == "order":
        preview["order"] = "213456"
        preview["response"] = '{"team_order":"213456"}'
    elif mutation == "derived_critic":
        preview["critic"] = {
            "applied": True,
            "revised_order": "123456",
            "critic_response": '{"revised_order":"123456"}',
        }
    else:
        preview["memory_decision"]["memory_telemetry"]["l5_skill_count"] = 1
    preview_path.write_text(json.dumps(preview) + "\n", encoding="utf-8")
    envelope["artifacts"]["preview_llm_log"] = _descriptor(preview_path)

    row = normalize_runner_result(job, envelope)
    assert row["prompt_telemetry_failures"] > 0


def test_prompt_audit_joins_canonical_tool_resolution_by_call_id(tmp_path):
    schedule = _schedule()
    job = next(job for job in schedule["jobs"] if job["phase"] == "holdout")
    envelope = _runner_envelope(job, tmp_path)
    llm_path = tmp_path / "battle" / "langgraph_llm_log.jsonl"
    tool_path = tmp_path / "battle" / "langgraph_tool_log.jsonl"
    llm_rows = [json.loads(line) for line in llm_path.read_text().splitlines()]
    llm_rows[0]["tool_calls"] = [
        {
            "id": "call-damage-1",
            "name": "calculate_damage",
            "args": {"move_name": "earthquake"},
        }
    ]
    llm_path.write_text(
        "".join(json.dumps(item) + "\n" for item in llm_rows), encoding="utf-8"
    )
    tool_row = {
        "schema": "pokechamp-langgraph-tool-resolution-v1",
        "battle_tag": "battle-agenticsts-1",
        "turn": 1,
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
    tool_path.write_text(json.dumps(tool_row) + "\n", encoding="utf-8")
    envelope["artifacts"]["langgraph_llm_log"] = _descriptor(llm_path)
    envelope["artifacts"]["langgraph_tool_log"] = _descriptor(tool_path)

    row = normalize_runner_result(job, envelope)
    assert row["prompt_telemetry_failures"] == 0

    wrong_id = copy.deepcopy(envelope)
    tool_row["tool_call"]["id"] = "call-swapped"
    tool_path.write_text(json.dumps(tool_row) + "\n", encoding="utf-8")
    wrong_id["artifacts"]["langgraph_tool_log"] = _descriptor(tool_path)
    assert normalize_runner_result(job, wrong_id)["prompt_telemetry_failures"] > 0


def test_normalize_runner_result_fails_closed_until_train_postrun_is_audited(tmp_path):
    schedule = _schedule()
    job = next(job for job in schedule["jobs"] if job["phase"] == "train")
    envelope = _runner_envelope(job, tmp_path)

    unaudited = normalize_runner_result(job, envelope)
    assert unaudited["postrun_failures"] == 1
    assert unaudited["postrun_audit_complete"] is False

    envelope["postrun"] = {
        "completed": True,
        "postrun_failures": 0,
        "hard_harm_count": 0,
        "candidate_disposition": "none",
        "trigger_precision": 0.75,
        "trigger_precision_numerator": 3,
        "trigger_precision_denominator": 4,
    }
    incomplete = normalize_runner_result(job, envelope)
    assert incomplete["postrun_audit_complete"] is False
    assert incomplete["hidden_leak_count"] == 1
    assert incomplete["public_validation_failures"] == 1
    assert incomplete["mechanics_validation_failures"] == 1

    envelope["postrun"].update(
        {
            "hidden_leak_count": 0,
            "protected_split_violations": 0,
            "public_validation_failures": 0,
            "mechanics_validation_failures": 0,
        }
    )
    audited = normalize_runner_result(job, envelope)
    assert audited["postrun_failures"] == 0
    assert audited["postrun_audit_complete"] is True
    assert audited["candidate_disposition"] == "none"
    assert audited["trigger_precision"] == 0.75
    assert audited["trigger_precision_numerator"] == 3
    assert audited["trigger_precision_denominator"] == 4
    assert {field: audited[field] for field in ZERO_HARD_FIELDS} == ZERO_HARD_FIELDS


def test_normalize_runner_result_recomputes_action_legality_from_snapshot(tmp_path):
    schedule = _schedule()
    job = next(job for job in schedule["jobs"] if job["phase"] == "holdout")
    envelope = _runner_envelope(job, tmp_path)
    decisions_path = tmp_path / "battle" / "memory" / "decisions.jsonl"
    decisions = [
        json.loads(line)
        for line in decisions_path.read_text(encoding="utf-8").splitlines()
    ]
    decisions[1]["actual_action_id"] = "move:earthquake:tera"
    decisions_path.write_text(
        "".join(json.dumps(decision) + "\n" for decision in decisions),
        encoding="utf-8",
    )
    envelope["artifacts"]["decisions_jsonl"] = _descriptor(decisions_path)

    with pytest.raises(EvolutionAnalysisError, match="executed action is not legal"):
        normalize_runner_result(job, envelope)


def test_normalize_runner_result_rejects_inconsistent_action_flags(tmp_path):
    schedule = _schedule()
    job = next(job for job in schedule["jobs"] if job["phase"] == "holdout")
    envelope = _runner_envelope(job, tmp_path)
    decisions_path = tmp_path / "battle" / "memory" / "decisions.jsonl"
    decisions = [
        json.loads(line)
        for line in decisions_path.read_text(encoding="utf-8").splitlines()
    ]
    decisions[1]["legal"] = False
    decisions_path.write_text(
        "".join(json.dumps(decision) + "\n" for decision in decisions),
        encoding="utf-8",
    )
    envelope["artifacts"]["decisions_jsonl"] = _descriptor(decisions_path)

    with pytest.raises(EvolutionAnalysisError, match="proposal legality differs"):
        normalize_runner_result(job, envelope)


def test_two_way_bootstrap_is_deterministic_and_resamples_both_dimensions():
    matrix = [
        [1 if column < 15 else 0 for column in range(30)],
        [0 for _ in range(30)],
        [-1 if column >= 15 else 0 for column in range(30)],
    ]
    first = two_way_cluster_bootstrap(matrix, samples=500, seed=17)
    second = two_way_cluster_bootstrap(matrix, samples=500, seed=17)
    assert first == second
    assert first["ci95"][0] < first["effect"] < first["ci95"][1]

    positive = two_way_cluster_bootstrap([[1, 1], [1, 1]], samples=20, seed=1)
    assert positive["ci95"] == pytest.approx([100.0, 100.0])


def test_analyzer_promotes_strong_complete_result_and_reports_mcnemar():
    rows = _holdout_rows()
    rows[0]["candidate_disposition"] = "probation"
    rows[0]["candidate_dispositions"] = {"probation": 1, "active": 1}
    report = analyze_agenticsts_evolution(rows, bootstrap_samples=200, bootstrap_seed=7)

    assert report["validation"]["paired_cells"] == 90
    assert report["primary"]["delta_pp"] == pytest.approx(100.0)
    assert report["primary"]["two_way_cluster_bootstrap_ci95_pp"] == pytest.approx(
        [100.0, 100.0]
    )
    assert report["gates"]["promotion"] is True
    assert all(row["M4_win_M1_nonwin"] == 30 for row in report["per_lineage"])
    assert all(row["mcnemar_exact_p"] < 0.001 for row in report["per_lineage"])
    assert report["followup_sample_estimate"]["two_way_recommendation"]
    assert report["candidate_dispositions"] == {"active": 1, "probation": 1}
    assert exact_mcnemar_p(4, 6) == pytest.approx(0.75390625)


def test_tie_is_nonwin_but_unresolved_or_store_mutation_is_fatal():
    rows = _holdout_rows(m1="tie", m4="loss")
    report = analyze_agenticsts_evolution(rows, bootstrap_samples=20)
    assert report["primary"]["delta_pp"] == 0
    assert report["validation"]["ties_counted_as_nonwins"] is True

    unresolved = copy.deepcopy(rows)
    unresolved[0]["finished"] = False
    unresolved[0]["outcome"] = "unresolved"
    with pytest.raises(EvolutionAnalysisError, match="unresolved"):
        analyze_agenticsts_evolution(unresolved, bootstrap_samples=20)

    mutated = copy.deepcopy(rows)
    mutated[0]["memory_store_hash_end"] = _digest(999)
    with pytest.raises(EvolutionAnalysisError, match="store hash changed"):
        analyze_agenticsts_evolution(mutated, bootstrap_samples=20)


def test_analyzer_rejects_missing_pair_and_blocks_hard_or_cost_regression():
    rows = _holdout_rows()
    with pytest.raises(EvolutionAnalysisError, match="180 HOLDOUT"):
        analyze_agenticsts_evolution(rows[:-1], bootstrap_samples=20)

    preview_disabled = copy.deepcopy(rows)
    preview_disabled[0]["preview_memory_enabled"] = False
    with pytest.raises(EvolutionAnalysisError, match="preview-memory"):
        analyze_agenticsts_evolution(preview_disabled, bootstrap_samples=20)

    hard = copy.deepcopy(rows)
    hard[0]["hidden_leak_count"] = 1
    report = analyze_agenticsts_evolution(hard, bootstrap_samples=20)
    assert report["gates"]["hard_failures_zero"] is False
    assert report["gates"]["promotion"] is False

    expensive = copy.deepcopy(rows)
    for row in expensive:
        if row["arm"] == "M4":
            row["prompt_tokens"] = 1300
            row["llm_calls"] = 12
            row["elapsed_seconds"] = 120
    report = analyze_agenticsts_evolution(expensive, bootstrap_samples=20)
    assert report["gates"]["tokens_within_5pct"] is False
    assert report["gates"]["calls_within_5pct"] is False
    assert report["gates"]["elapsed_within_10pct"] is False
    assert report["gates"]["promotion"] is False
