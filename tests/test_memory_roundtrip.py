"""to_dict / from_dict round-trip is lossless and oracle-free.

frozenset <-> sorted list, tuple <-> list, nested dataclasses restored. After
a round-trip a snapshot carries no oracle/forbidden fields (the read contract
re-runs on load).
"""

from __future__ import annotations

import pytest

from .memory_helpers import (
    make_episode,
    make_guide,
    make_provenance,
    make_skill,
    make_snapshot,
)

from pokechamp.memory import (
    BattleEpisode,
    BattleMemorySnapshot,
    DecisionTelemetry,
    MatchupGuide,
    OracleLeakError,
    Provenance,
    Skill,
    SkillTrigger,
)


def test_provenance_roundtrip():
    p = make_provenance(source="seed")
    d = p.to_dict()
    assert Provenance.from_dict(d) == p
    assert isinstance(d["schema_version"], int)


def test_snapshot_roundtrip_preserves_tuples():
    s = make_snapshot(
        revealed_opp_species=("kingambit", "gholdengo"),
        revealed_opp_moves=("suckerpunch",),
        hazards=("stealthrock",),
    )
    d = s.to_dict()
    # tuples serialize as lists (order preserved)
    assert d["revealed_opponent_moves"] == ["suckerpunch"]
    assert d["hazards"] == ["stealthrock"]
    s2 = BattleMemorySnapshot.from_dict(d)
    assert s2 == s
    assert isinstance(s2.revealed_opponent_moves, tuple)


def test_snapshot_roundtrip_is_oracle_free():
    s = make_snapshot()
    # from_dict re-runs the read contract; a clean round-trip must not raise.
    assert BattleMemorySnapshot.from_dict(s.to_dict()) == s


def test_episode_roundtrip():
    ep = make_episode(episode_id="ep-x")
    d = ep.to_dict()
    assert isinstance(d["public_snapshot_summary"], dict)
    assert BattleEpisode.from_dict(d) == ep


def test_guide_roundtrip():
    g = make_guide(guide_id="g-x", confidence=0.66)
    d = g.to_dict()
    assert MatchupGuide.from_dict(d) == g
    assert d["confidence"] == 0.66


def test_skill_trigger_roundtrip_frozenset_to_sorted_list():
    t = SkillTrigger(
        decision_type="normal_move",
        opponent_species_prefix=frozenset({"kingambit", "gholdengo"}),
        requires_moves=frozenset({"suckerpunch"}),
        min_turn=8,
    )
    d = t.to_dict()
    assert d["opponent_species_prefix"] == ["gholdengo", "kingambit"]  # sorted
    assert d["requires_moves"] == ["suckerpunch"]
    t2 = SkillTrigger.from_dict(d)
    assert t2 == t
    assert isinstance(t2.opponent_species_prefix, frozenset)
    assert isinstance(t2.requires_moves, frozenset)


def test_skill_roundtrip_preserves_nested_trigger():
    sk = make_skill(
        skill_id="sk-x",
        trigger=SkillTrigger(opponent_species_prefix=frozenset({"kingambit"})),
    )
    sk2 = Skill.from_dict(sk.to_dict())
    assert sk2 == sk
    assert isinstance(sk2.trigger, SkillTrigger)
    assert isinstance(sk2.trigger.opponent_species_prefix, frozenset)


def test_decision_telemetry_roundtrip():
    dt = DecisionTelemetry(
        timestamp=1.0,
        battle_tag="b",
        battle_format="gen9ou",
        turn=5,
        decision_index=0,
        decision_type="normal_move",
        snapshot_id="s",
        snapshot_fingerprint="abc",
        retrieved_skill_ids=("s1", "s2"),
        guide_id="g1",
        estimated_tokens=42,
        failopen=False,
        action_chosen="earthquake",
        legal_action_count=3,
        action_source_response='  {"move":"earthquake"}\n',
        action_parse_mode="json",
    )
    roundtrip = DecisionTelemetry.from_dict(dt.to_dict())
    assert roundtrip == dt
    assert roundtrip.guide_id == "g1"
    assert roundtrip.action_source_response == '  {"move":"earthquake"}\n'
    assert roundtrip.action_parse_mode == "json"
    # snapshot defaults to None (a pre-Phase-B / stale row).
    assert DecisionTelemetry.from_dict(dt.to_dict()).snapshot is None


def test_decision_telemetry_snapshot_roundtrip():
    # B1: the full embedded snapshot survives a round-trip intact.
    snap = make_snapshot().to_dict()
    dt = DecisionTelemetry(
        timestamp=1.0,
        battle_tag="b",
        battle_format="gen9ou",
        turn=5,
        decision_index=0,
        decision_type="normal_move",
        snapshot_id="s",
        snapshot_fingerprint="abc",
        estimated_tokens=42,
        snapshot=snap,
    )
    rt = DecisionTelemetry.from_dict(dt.to_dict())
    assert rt.snapshot == snap
    assert rt.snapshot["available_actions"] == [
        "move:earthquake",
        "move:extremespeed",
    ]


def test_decision_telemetry_none_snapshot_roundtrip():
    # An explicitly-None snapshot (stale pre-Phase-B log) round-trips to None.
    dt = DecisionTelemetry(
        timestamp=1.0,
        battle_tag="b",
        battle_format="gen9ou",
        turn=5,
        decision_index=0,
        decision_type="normal_move",
        snapshot_id="s",
        snapshot_fingerprint="abc",
        snapshot=None,
    )
    assert DecisionTelemetry.from_dict(dt.to_dict()).snapshot is None


def test_snapshot_with_oracle_field_rejected_on_load():
    d = make_snapshot().to_dict()
    d["won"] = True
    with pytest.raises(OracleLeakError):
        BattleMemorySnapshot.from_dict(d)
