"""SkillTrigger AND-matching, effective_priority, slot quota, exploration."""

from __future__ import annotations

from .memory_helpers import make_skill, make_snapshot, write_store

from pokechamp.memory import Skill, SkillStore, SkillTrigger


def _store(tmp_path, skills):
    write_store(str(tmp_path), skills=skills)
    return SkillStore(str(tmp_path / "skills.json"))


def _wildcard(category="combat", **kw):
    return make_skill(category=category, trigger=SkillTrigger(), **kw)


# --------------------------------------------------------------------------- #
# SkillTrigger.matches — AND semantics
# --------------------------------------------------------------------------- #
def test_pure_wildcard_trigger_always_matches():
    assert SkillTrigger().matches(make_snapshot()) == (True, 1.0)


def test_decision_type_condition():
    t = SkillTrigger(decision_type="normal_move")
    assert t.matches(make_snapshot(decision_type="normal_move")) == (True, 1.0)
    assert t.matches(make_snapshot(decision_type="forced_switch")) == (False, 0.0)


def test_opponent_species_prefix_condition():
    t = SkillTrigger(opponent_species_prefix=frozenset({"kingambit"}))
    assert t.matches(make_snapshot(opp_species="kingambit"))[0] is True
    assert t.matches(make_snapshot(opp_species="dragonite")) == (False, 0.0)


def test_requires_moves_subset_condition():
    t = SkillTrigger(requires_moves=frozenset({"suckerpunch"}))
    assert (
        t.matches(make_snapshot(revealed_opp_moves=("suckerpunch", "kowtowcleave")))[0]
        is True
    )
    assert t.matches(make_snapshot(revealed_opp_moves=("kowtowcleave",))) == (
        False,
        0.0,
    )


def test_requires_enemy_abilities_subset_condition():
    t = SkillTrigger(requires_enemy_abilities=frozenset({"defiant"}))
    assert t.matches(make_snapshot(revealed_opp_abilities=("defiant",)))[0] is True
    assert t.matches(make_snapshot(revealed_opp_abilities=())) == (False, 0.0)


def test_min_turn_and_max_turn_conditions():
    t = SkillTrigger(min_turn=8, max_turn=15)
    assert t.matches(make_snapshot(turn=10))[0] is True
    assert t.matches(make_snapshot(turn=5))[0] is False  # below min
    assert t.matches(make_snapshot(turn=20))[0] is False  # above max


def test_hp_bucket_condition():
    t = SkillTrigger(hp_bucket="critical")
    assert t.matches(make_snapshot(active_hp_fraction=0.1))[0] is True
    assert t.matches(make_snapshot(active_hp_fraction=0.9))[0] is False


def test_weather_and_terrain_conditions():
    t = SkillTrigger(weather="rain", terrain="electricterrain")
    assert (
        t.matches(make_snapshot(weather="rain", terrain="electricterrain"))[0] is True
    )
    assert (
        t.matches(make_snapshot(weather="sun", terrain="electricterrain"))[0] is False
    )


def test_and_semantics_one_failure_rejects():
    t = SkillTrigger(decision_type="normal_move", min_turn=8)
    assert t.matches(make_snapshot(decision_type="normal_move", turn=5)) == (False, 0.0)


# --------------------------------------------------------------------------- #
# effective_priority formula
# --------------------------------------------------------------------------- #
def test_effective_priority_formula():
    s = Skill(skill_id="x", name="X", priority=2.0, confidence=0.8, usage_count=3)
    # 2.0*0.8 + min(3,10)*2.0*0.8 = 1.6 + 4.8 = 6.4
    assert s.effective_priority == 6.4


def test_effective_priority_caps_usage_at_ten():
    s = Skill(skill_id="x", name="X", priority=2.0, confidence=0.8, usage_count=15)
    # 1.6 + min(15,10)*1.6 = 1.6 + 16.0 = 17.6
    assert s.effective_priority == 17.6


# --------------------------------------------------------------------------- #
# SkillStore.query — slot quota, exploration bonus, deactivated exclusion
# --------------------------------------------------------------------------- #
def test_slot_quota_seed_guarantee_dominates(tmp_path):
    skills = [_wildcard(skill_id=f"seed-{i}", source="seed") for i in range(5)]
    res = _store(tmp_path, skills).query(make_snapshot(), category="combat", limit=3)
    assert len(res) == 3
    assert all(s.provenance.source == "seed" for s, _ in res)


def test_slot_quota_blends_seed_and_nonseed(tmp_path):
    skills = [_wildcard(skill_id="seed-1", source="seed", priority=5.0)]
    skills += [
        _wildcard(skill_id=f"live-{i}", source="live", priority=1.0) for i in range(5)
    ]
    res = _store(tmp_path, skills).query(make_snapshot(), category="combat", limit=3)
    sources = [s.provenance.source for s, _ in res]
    assert sources.count("seed") == 1
    assert sources.count("live") == 2


def test_exploration_bonus_prioritizes_unused_skill(tmp_path):
    # Same priority/confidence; the never-used one gets +SKILL_EXPLORATION_BONUS
    # and outscores the once-used one despite lower effective_priority.
    skills = [
        _wildcard(skill_id="used", usage_count=1, priority=1.0, source="seed"),
        _wildcard(skill_id="fresh", usage_count=0, priority=1.0, source="seed"),
    ]
    res = _store(tmp_path, skills).query(make_snapshot(), category="combat", limit=2)
    assert res[0][0].skill_id == "fresh"
    assert res[0][1] > res[1][1]


def test_deactivated_skills_excluded(tmp_path):
    skills = [
        _wildcard(skill_id="active", status="active"),
        _wildcard(skill_id="dead", status="deactivated"),
    ]
    res = _store(tmp_path, skills).query(make_snapshot(), category="combat", limit=2)
    assert [s.skill_id for s, _ in res] == ["active"]
