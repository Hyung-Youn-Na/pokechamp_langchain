"""Categorical keys: retrieval never crosses format / decision-type lines.

Retrieval queries only the store matching the categorical key, so a similar
matchup in a different format — or a guide below the confidence threshold —
is never mis-remembered.
"""

from __future__ import annotations

from .memory_helpers import (
    make_episode,
    make_guide,
    make_snapshot,
    write_store,
)

from pokechamp.memory import (
    field_state_key,
    matchup_key,
    multi_species_key,
    open_read_only_memory_service,
)


def _service(store_dir):
    service, _ = open_read_only_memory_service(
        store_dir,
        telemetry_dir=None,
        git_commit="t",
        experiment_id="t",
        model="t",
        prompt_algo="react",
        source="seed",
    )
    return service


def test_matchup_key_preserves_ours_opponent_direction():
    a = matchup_key("dragonite", "kingambit", "gen9ou")
    b = matchup_key("kingambit", "dragonite", "gen9ou")
    assert a == "ours:dragonite|opp:kingambit@gen9ou"
    assert b == "ours:kingambit|opp:dragonite@gen9ou"
    assert a != b


def test_multi_species_key_is_sorted():
    assert multi_species_key(["gholdengo", "dragonite"]) == "multi:dragonite+gholdengo"


def test_field_state_key_canonicalizes_enum_slugs_and_hazard_order():
    first = field_state_key(
        _Named("SAND_STORM"),
        _Named("ELECTRIC_TERRAIN"),
        ("Spikes:2", "Stealth Rock:1"),
        ("SideCondition.TOXIC_SPIKES:1",),
    )
    second = field_state_key(
        "sandstorm",
        "electricterrain",
        ("stealthrock:1", "spikes:2"),
        ("toxicspikes:1",),
    )
    assert first == second


class _Named:
    def __init__(self, name):
        self.name = name


def test_episodes_from_other_format_excluded(tmp_path):
    same = make_episode(episode_id="ep-gen9", battle_format="gen9ou")
    other = make_episode(
        episode_id="ep-gen8",
        battle_format="gen8ou",
        matchup_key_str=matchup_key("dragonite", "kingambit", "gen8ou"),
    )
    write_store(str(tmp_path), episodes=[same, other])
    service = _service(str(tmp_path))
    ctx = service.retrieve(make_snapshot(battle_format="gen9ou"))
    assert "ep-gen9" in ctx.working_context.episode_ids
    assert "ep-gen8" not in ctx.working_context.episode_ids


def test_guide_below_confidence_threshold_excluded(tmp_path):
    weak = make_guide(confidence=0.2, guide_id="guide-weak")
    write_store(str(tmp_path), guides=[weak])
    service = _service(str(tmp_path))
    ctx = service.retrieve(make_snapshot())
    assert ctx.working_context.guide_id is None
    assert "## Matchup Guide" not in ctx.rendered_context


def test_guide_above_confidence_threshold_included(tmp_path):
    strong = make_guide(confidence=0.7, guide_id="guide-strong")
    write_store(str(tmp_path), guides=[strong])
    service = _service(str(tmp_path))
    ctx = service.retrieve(make_snapshot())
    assert ctx.working_context.guide_id == "guide-strong"
    assert "## Matchup Guide" in ctx.rendered_context


def test_guide_retrieval_does_not_cross_matchup_direction(tmp_path):
    forward = make_guide(
        matchup_key_str=matchup_key("dragonite", "kingambit", "gen9ou"),
        guide_id="forward",
    )
    reverse = make_guide(
        matchup_key_str=matchup_key("kingambit", "dragonite", "gen9ou"),
        guide_id="reverse",
    )
    write_store(str(tmp_path), guides=[forward, reverse])
    context = _service(str(tmp_path)).retrieve(
        make_snapshot(active_species="dragonite", opp_species="kingambit")
    )
    assert context.working_context.guide_id == "forward"
    assert "reverse" not in context.rendered_context
