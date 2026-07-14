"""Audited v2 parent-store fixtures and corrected mechanics triggers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pokechamp.memory.evolution.artifacts import canonical_json_bytes, sha256_bytes
from pokechamp.memory.models import BattleMemorySnapshot
from pokechamp.memory.p0_audit import P0AuditError, validate_p0_bundle
from pokechamp.memory.stores import EpisodeStore, GuideStore, SkillStore

from .memory_helpers import make_snapshot


P0 = Path(__file__).resolve().parents[1] / "pokechamp" / "memory" / "seed" / "gen9ou-v2"


def _snapshot(**updates) -> BattleMemorySnapshot:
    payload = make_snapshot().to_dict()
    payload.update(updates)
    for field in (
        "matchup_key",
        "opponent_team_key",
        "field_state_key",
        "turn_bucket",
        "hp_bucket",
    ):
        payload[field] = ""
    return BattleMemorySnapshot.from_dict(payload)


def _skills():
    return {
        skill.skill_id: skill
        for skill in SkillStore(
            str(P0 / "skills.json"), read_only=True, expected_schema_version=2
        ).all()
    }


def _audit():
    return json.loads((P0 / "audit.json").read_text(encoding="utf-8"))


def test_p0_quarantines_actionless_l4_and_symmetric_guides():
    assert (
        EpisodeStore(
            str(P0 / "episodes.jsonl"),
            read_only=True,
            expected_schema_version=2,
        ).all()
        == []
    )
    assert (
        GuideStore(
            str(P0 / "guides.json"),
            read_only=True,
            expected_schema_version=2,
        ).all()
        == []
    )


def test_p0_skills_are_v2_active_and_fully_gated():
    skills = _skills()
    assert len(skills) == 5
    for skill in skills.values():
        assert skill.status == "active"
        assert skill.provenance.schema_version == 2
        assert skill.provenance.format == "pokechamp-memory-v2"
        assert {g.gate for g in skill.gate_results} == {
            "public_schema",
            "game_fact",
            "source_trigger",
            "duplicate_contradiction",
            "redecision_b3",
        }
        assert all(g.passed for g in skill.gate_results)
        assert skill.hard_harm_count == 0


def test_p0_active_skill_evidence_is_resolvable_and_replayable():
    audit = _audit()
    fixtures = audit["evidence_fixtures"]
    assert audit["evidence_schema"] == "pokechamp-p0-gate-evidence-v1"

    for skill in _skills().values():
        assert skill.evidence_decision_ids
        redecision = next(
            gate for gate in skill.gate_results if gate.gate == "redecision_b3"
        )
        for evidence_id in skill.evidence_decision_ids:
            fixture = fixtures[evidence_id]
            unsigned = {
                key: value for key, value in fixture.items() if key != "fixture_sha256"
            }
            assert fixture["fixture_sha256"] == sha256_bytes(
                canonical_json_bytes(unsigned)
            )
            assert evidence_id in redecision.evidence_ids

            source_payload = fixture["source_state"]
            source = BattleMemorySnapshot.from_dict(source_payload)
            assert skill.trigger.matches(source)[0] is True
            assert source.available_actions

            for override in fixture["negative_state_overrides"]:
                negative_payload = {**source_payload, **override}
                negative = BattleMemorySnapshot.from_dict(negative_payload)
                assert skill.trigger.matches(negative)[0] is False

            responses = [
                json.loads(response) for response in fixture["b3_raw_responses"]
            ]
            assert len(responses) == 3
            for response in responses:
                for field in ("parse_valid", "legal", "helpful", "hard_harm"):
                    assert type(response[field]) is bool
                assert isinstance(response["action_id"], str)
                assert response["action_id"] in source.available_actions
            assert all(row["parse_valid"] and row["legal"] for row in responses)
            assert sum(row["helpful"] for row in responses) >= 2
            assert not any(row["hard_harm"] for row in responses)


def test_p0_audit_accounts_for_every_active_skill_fixture():
    fixtures = set(_audit()["evidence_fixtures"])
    referenced = {
        evidence_id
        for skill in _skills().values()
        for evidence_id in skill.evidence_decision_ids
    }
    assert fixtures == referenced


def test_reusable_p0_admission_replays_the_complete_audit():
    report = validate_p0_bundle(
        audit=_audit(),
        episodes=[],
        guides=json.loads((P0 / "guides.json").read_text(encoding="utf-8")),
        skills=json.loads((P0 / "skills.json").read_text(encoding="utf-8")),
    )
    assert set(report["active_skill_ids"]) == set(_skills())
    assert len(report["evidence_fixture_sha256"]) == 5


def test_p0_source_team_provenance_declares_no_team_derived_active_records():
    report = validate_p0_bundle(
        audit=_audit(),
        episodes=[],
        guides={},
        skills=json.loads((P0 / "skills.json").read_text(encoding="utf-8")),
    )
    provenance = report["source_team_provenance"]
    assert provenance["status"] == "no_team_derived_active_records"
    assert provenance["legacy_source_status"] == "unavailable"
    assert provenance["active_record_team_fingerprints"] == []


def test_p0_admission_rejects_self_consistent_forged_skill_hash():
    audit = _audit()
    skills = json.loads((P0 / "skills.json").read_text(encoding="utf-8"))
    forged = next(
        skill
        for skill in skills
        if skill["skill_id"] == "p0-skill-kingambit-sucker-punch"
    )
    forged["policy"] = f'{forged["policy"]} Forged policy suffix.'
    forged_hash = sha256_bytes(canonical_json_bytes(forged))
    audit["skill_sha256"][forged["skill_id"]] = forged_hash

    assert audit["skill_sha256"][forged["skill_id"]] == sha256_bytes(
        canonical_json_bytes(forged)
    )
    with pytest.raises(P0AuditError, match="registered parent"):
        validate_p0_bundle(
            audit=audit,
            episodes=[],
            guides={},
            skills=skills,
        )


def test_p0_admission_rejects_self_consistent_forged_fixture_hash():
    audit = _audit()
    fixture_id = "p0-fixture:tera-availability-plan"
    fixture = audit["evidence_fixtures"][fixture_id]
    fixture["source_state"]["turn"] += 1
    unsigned = {key: value for key, value in fixture.items() if key != "fixture_sha256"}
    fixture["fixture_sha256"] = sha256_bytes(canonical_json_bytes(unsigned))

    assert fixture["fixture_sha256"] == sha256_bytes(canonical_json_bytes(unsigned))
    with pytest.raises(P0AuditError, match="fixture digest differs"):
        validate_p0_bundle(
            audit=audit,
            episodes=[],
            guides={},
            skills=json.loads((P0 / "skills.json").read_text(encoding="utf-8")),
        )


def test_reusable_p0_admission_rejects_forged_b3_evidence():
    audit = _audit()
    raw = audit["evidence_fixtures"]["p0-fixture:tera-availability-plan"][
        "b3_raw_responses"
    ][0]
    response = json.loads(raw)
    response["legal"] = False
    audit["evidence_fixtures"]["p0-fixture:tera-availability-plan"]["b3_raw_responses"][
        0
    ] = json.dumps(response)
    with pytest.raises(P0AuditError, match="fixture digest differs"):
        validate_p0_bundle(
            audit=audit,
            episodes=[],
            guides={},
            skills=json.loads((P0 / "skills.json").read_text(encoding="utf-8")),
        )


def test_sucker_punch_policy_does_not_claim_next_turn_lockout():
    skill = _skills()["p0-skill-kingambit-sucker-punch"]
    positive = _snapshot(
        opponent_active_species="kingambit",
        revealed_opponent_moves=["suckerpunch"],
    )
    negative = _snapshot(
        opponent_active_species="kingambit",
        revealed_opponent_moves=[],
    )
    assert skill.trigger.matches(positive)[0] is True
    assert skill.trigger.matches(negative)[0] is False
    assert "may select Sucker Punch again next turn" in skill.policy
    assert "cannot re-select" not in skill.policy


def test_rapid_spin_requires_legal_move_and_own_hazards():
    skill = _skills()["p0-skill-rapid-spin-own-side"]
    positive = _snapshot(
        legal_actions=[
            {
                "action_id": "move:rapidspin",
                "action_type": "move",
                "target_id": "rapidspin",
            }
        ],
        own_hazards=["stealthrock:1"],
        hazards=["stealthrock:1"],
    )
    no_hazards = _snapshot(
        legal_actions=[
            {
                "action_id": "move:rapidspin",
                "action_type": "move",
                "target_id": "rapidspin",
            }
        ],
        own_hazards=[],
        hazards=[],
    )
    no_spin = _snapshot(
        legal_actions=[
            {
                "action_id": "move:earthquake",
                "action_type": "move",
                "target_id": "earthquake",
            }
        ],
        own_hazards=["stealthrock:1"],
        hazards=["stealthrock:1"],
    )
    assert skill.trigger.matches(positive)[0] is True
    assert skill.trigger.matches(no_hazards)[0] is False
    assert skill.trigger.matches(no_spin)[0] is False
    assert "your side" in skill.policy


def test_tera_policy_requires_available_unused_tera_and_plan():
    skill = _skills()["p0-skill-tera-win-plan"]
    positive = _snapshot(can_tera=True, tera_used=False, my_plan="Dragonite sweep")
    already_used = _snapshot(can_tera=False, tera_used=True, my_plan="Dragonite sweep")
    no_plan = _snapshot(can_tera=True, tera_used=False, my_plan="")
    assert skill.trigger.matches(positive)[0] is True
    assert skill.trigger.matches(already_used)[0] is False
    assert skill.trigger.matches(no_plan)[0] is False
