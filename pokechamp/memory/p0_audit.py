"""Reusable admission validator for the audited gen9ou memory-v2 parent."""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from .evolution.artifacts import canonical_json_bytes, sha256_bytes
from .models import BattleMemorySnapshot, Skill


EXPECTED_P0_SKILL_IDS = frozenset(
    {
        "p0-skill-kingambit-sucker-punch",
        "p0-skill-rapid-spin-own-side",
        "p0-skill-tera-win-plan",
        "p0-skill-forced-switch-speed-control",
        "p0-skill-preserve-win-condition",
    }
)
EXPECTED_P0_SKILL_SHA256 = {
    "p0-skill-kingambit-sucker-punch": (
        "83c4a12573134b5571cc2eced7d338d22f2ea26a70ff2719dd745d9da4f64552"
    ),
    "p0-skill-rapid-spin-own-side": (
        "8c3709b2db747638203f2ca4b2ea124f8bcb99d4c9a9fc0a643756084b370013"
    ),
    "p0-skill-tera-win-plan": (
        "187fb900c1ab51d002169b43cee66adeeb26ad9d2c078b17144c9f794060a444"
    ),
    "p0-skill-forced-switch-speed-control": (
        "ae340278e0346e54d270ae569c7ca5c9bd04cb2cf57330817fc41b4675523410"
    ),
    "p0-skill-preserve-win-condition": (
        "9dec69d11caceb684a57e738def96d4fa6e22c339a9d7bf448123e6522f67cf8"
    ),
}
EXPECTED_P0_FIXTURE_SHA256 = {
    "p0-fixture:endgame-plan-present": (
        "d38afe7058e414a4942d0b00ca113bdcc4e9fe561b747c954a5c5829801345a7"
    ),
    "p0-fixture:forced-switch-options": (
        "54ff4f7de9d5cf6ed04d209f7e807348e0916182d587aa193e35d5273e8ca935"
    ),
    "p0-fixture:rapid-spin-own-hazards": (
        "586ec311dcffb69949e7da501099082b56aa24917c917c6cbddfa48ecdb12ae6"
    ),
    "p0-fixture:sucker-punch-positive-negative": (
        "8b5c274331384d8ea2e3e375468fe30c51b3c108c63d67d289834256dd3b6f86"
    ),
    "p0-fixture:tera-availability-plan": (
        "9a57903161e3b1d60a4dcd6aa4f342dc7352abf551ca29e5af018b584b10976d"
    ),
}
EXPECTED_P0_GATES = frozenset(
    {
        "public_schema",
        "game_fact",
        "source_trigger",
        "duplicate_contradiction",
        "redecision_b3",
    }
)


class P0AuditError(ValueError):
    """A proposed parent does not reproduce the audited P0 evidence."""


def _object(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise P0AuditError(f"{label} must be an object")
    return value


def validate_p0_bundle(
    *,
    audit: Mapping[str, Any],
    episodes: Sequence[Mapping[str, Any]],
    guides: Mapping[str, Any],
    skills: Sequence[Mapping[str, Any]],
    battle_format: str = "gen9ou",
) -> dict[str, Any]:
    """Replay trigger and B=3 evidence before a P0 can enter a protocol."""

    if audit.get("schema") != "pokechamp-p0-audit-v1":
        raise P0AuditError("unknown P0 audit schema")
    if audit.get("evidence_schema") != "pokechamp-p0-gate-evidence-v1":
        raise P0AuditError("P0 evidence schema is missing")
    if audit.get("battle_format") != battle_format:
        raise P0AuditError("P0 audit battle format differs")
    if set(audit.get("immutable_layers", ())) != {"L1", "L2"}:
        raise P0AuditError("P0 audit does not freeze L1/L2")
    if set(audit.get("writable_layers", ())) != {"L4", "L5"}:
        raise P0AuditError("P0 audit writable-layer contract differs")
    provenance = _object(
        audit.get("source_team_provenance"), "P0 source team provenance"
    )
    if (
        provenance.get("status") != "no_team_derived_active_records"
        or provenance.get("legacy_source_status") != "unavailable"
        or provenance.get("active_record_team_fingerprints") != []
        or not str(provenance.get("detail", "")).strip()
    ):
        raise P0AuditError(
            "P0 active records must explicitly audit zero team-derived inputs"
        )
    if episodes or guides:
        raise P0AuditError("audited P0 must quarantine all legacy L4 records")

    fixtures = _object(audit.get("evidence_fixtures"), "P0 evidence fixtures")
    parsed = [Skill.from_dict(dict(value)) for value in skills]
    active = {skill.skill_id: skill for skill in parsed if skill.status == "active"}
    if set(active) != EXPECTED_P0_SKILL_IDS or len(parsed) != len(active):
        raise P0AuditError("P0 active skill identity set differs")
    claimed_skill_hashes = _object(audit.get("skill_sha256"), "P0 skill hashes")
    if dict(claimed_skill_hashes) != EXPECTED_P0_SKILL_SHA256:
        raise P0AuditError("P0 audit skill hashes differ from the registered parent")
    actual_skill_hashes = {
        str(value.get("skill_id", "")): sha256_bytes(canonical_json_bytes(value))
        for value in skills
    }
    if actual_skill_hashes != EXPECTED_P0_SKILL_SHA256:
        raise P0AuditError("P0 skill content differs from the registered parent")

    referenced: set[str] = set()
    fixture_hashes: dict[str, str] = {}
    for skill in active.values():
        if skill.provenance.schema_version != 2 or skill.provenance.format != (
            "pokechamp-memory-v2"
        ):
            raise P0AuditError(f"{skill.skill_id} provenance is not memory-v2")
        if len(skill.evidence_decision_ids) != 1:
            raise P0AuditError(f"{skill.skill_id} must cite one fixture")
        if {gate.gate for gate in skill.gate_results} != EXPECTED_P0_GATES:
            raise P0AuditError(f"{skill.skill_id} gate set differs")
        if not all(gate.passed for gate in skill.gate_results):
            raise P0AuditError(f"{skill.skill_id} contains a failed gate")
        if (
            skill.exposure_count != 3
            or skill.helpful_count < 2
            or skill.hard_harm_count != 0
        ):
            raise P0AuditError(f"{skill.skill_id} audited counters differ")

        evidence_id = skill.evidence_decision_ids[0]
        referenced.add(evidence_id)
        fixture = _object(fixtures.get(evidence_id), evidence_id)
        claimed_hash = str(fixture.get("fixture_sha256", ""))
        unsigned = {
            str(key): value for key, value in fixture.items() if key != "fixture_sha256"
        }
        actual_hash = sha256_bytes(canonical_json_bytes(unsigned))
        if (
            claimed_hash != actual_hash
            or EXPECTED_P0_FIXTURE_SHA256.get(evidence_id) != actual_hash
        ):
            raise P0AuditError(f"{evidence_id} fixture digest differs")
        fixture_hashes[evidence_id] = actual_hash

        source_payload = _object(fixture.get("source_state"), "source_state")
        source = BattleMemorySnapshot.from_dict(dict(source_payload))
        if source.battle_format != battle_format or not source.available_actions:
            raise P0AuditError(f"{evidence_id} source state is incomplete")
        if not skill.trigger.matches(source)[0]:
            raise P0AuditError(f"{evidence_id} positive trigger does not match")
        negatives = fixture.get("negative_state_overrides")
        if not isinstance(negatives, list) or not negatives:
            raise P0AuditError(f"{evidence_id} has no negative trigger fixtures")
        for override in negatives:
            negative_payload = {**source_payload, **_object(override, "override")}
            negative = BattleMemorySnapshot.from_dict(dict(negative_payload))
            if skill.trigger.matches(negative)[0]:
                raise P0AuditError(f"{evidence_id} negative trigger matched")

        raw_responses = fixture.get("b3_raw_responses")
        if not isinstance(raw_responses, list) or len(raw_responses) != 3:
            raise P0AuditError(f"{evidence_id} must contain exactly B=3 responses")
        responses = []
        for raw in raw_responses:
            if not isinstance(raw, str):
                raise P0AuditError(f"{evidence_id} response is not raw JSON text")
            try:
                response = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise P0AuditError(f"{evidence_id} response is not JSON") from exc
            response = _object(response, "B=3 response")
            for field in ("parse_valid", "legal", "helpful", "hard_harm"):
                if type(response.get(field)) is not bool:
                    raise P0AuditError(f"{evidence_id} {field} is not boolean")
            action_id = response.get("action_id")
            if (
                not isinstance(action_id, str)
                or action_id not in source.available_actions
            ):
                raise P0AuditError(f"{evidence_id} response action is not legal")
            responses.append(response)
        if not all(row["parse_valid"] and row["legal"] for row in responses):
            raise P0AuditError(f"{evidence_id} B=3 parse/legal gate failed")
        if sum(row["helpful"] for row in responses) < 2:
            raise P0AuditError(f"{evidence_id} B=3 helpful gate failed")
        if any(row["hard_harm"] for row in responses):
            raise P0AuditError(f"{evidence_id} B=3 hard-harm gate failed")
        redecision = next(
            gate for gate in skill.gate_results if gate.gate == "redecision_b3"
        )
        if evidence_id not in redecision.evidence_ids:
            raise P0AuditError(f"{evidence_id} is absent from redecision gate")

    if set(fixtures) != referenced or fixture_hashes != EXPECTED_P0_FIXTURE_SHA256:
        raise P0AuditError("P0 contains unreferenced or missing evidence fixtures")
    return {
        "schema": "pokechamp-p0-admission-v1",
        "battle_format": battle_format,
        "source_team_provenance": dict(provenance),
        "active_skill_ids": sorted(active),
        "skill_sha256": dict(sorted(actual_skill_hashes.items())),
        "evidence_fixture_sha256": dict(sorted(fixture_hashes.items())),
    }


__all__ = [
    "EXPECTED_P0_GATES",
    "EXPECTED_P0_FIXTURE_SHA256",
    "EXPECTED_P0_SKILL_IDS",
    "EXPECTED_P0_SKILL_SHA256",
    "P0AuditError",
    "validate_p0_bundle",
]
