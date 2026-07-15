"""Focused tests for the directional, evolvable memory-v2 read contract."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import orjson
import pytest

from pokechamp.memory import (
    BattleMemorySnapshot,
    MEMORY_FORMAT,
    SCHEMA_VERSION,
    DecisionSegment,
    MemoryLayers,
    PublicInfoMask,
    Provenance,
    SkillTrigger,
    StoreHashMismatchError,
    StoreMutationError,
    StoreSchemaError,
    TelemetryStore,
    action_to_id,
    build_memory_snapshot,
    build_provenance,
    compute_store_hash,
    json_source_action_id,
    matchup_key,
    open_read_only_memory_service,
    preview_response_supports_order,
    trim_working_context,
    WorkingContext,
)
from pokechamp.memory.config import PUBLIC_INFO_MASK_DEFAULT

from .memory_helpers import (
    make_episode,
    make_guide,
    make_skill,
    make_snapshot,
    write_store,
)


class _EnumValue:
    def __init__(self, name: str) -> None:
        self.name = name


def _service(path, **kwargs):
    service, store_hash = open_read_only_memory_service(
        str(path),
        telemetry_dir=None,
        git_commit="test",
        experiment_id="test",
        model="test",
        prompt_algo="react",
        **kwargs,
    )
    return service, store_hash


def test_snapshot_v2_canonical_weather_hazards_actions_tera_and_plan():
    active = SimpleNamespace(species="Great Tusk", current_hp_fraction=0.75)
    opponent = SimpleNamespace(
        species="Gholdengo", moves={"makeitrain": object()}, ability="goodasgold"
    )
    switch = SimpleNamespace(species="Dragonite")
    own_tera = SimpleNamespace(terastallized=False)
    battle = SimpleNamespace(
        turn=12,
        battle_tag="battle-x",
        teampreview=False,
        force_switch=False,
        active_pokemon=active,
        opponent_active_pokemon=opponent,
        opponent_team={},
        weather={_EnumValue("SANDSTORM"): 3},
        fields={_EnumValue("ELECTRIC_TERRAIN"): 4},
        side_conditions={
            _EnumValue("SPIKES"): 2,
            _EnumValue("REFLECT"): 8,
        },
        opponent_side_conditions={_EnumValue("STEALTH_ROCK"): 9},
        available_moves=[SimpleNamespace(id="rapidspin")],
        available_switches=[switch],
        can_tera=True,
        can_dynamax=False,
        team={"p1": own_tera},
    )
    snapshot = build_memory_snapshot(
        battle,
        {"my_plan": "Preserve Great Tusk", "opp_win_condition": "Gholdengo sweep"},
        0,
        "gen9ou",
        build_provenance(model="test"),
        experience_index=7,
    )

    assert snapshot.weather == "sandstorm"
    assert snapshot.terrain == "electricterrain"
    assert snapshot.own_hazards == ("spikes:2",)
    assert snapshot.opponent_hazards == ("stealthrock:1",)
    assert snapshot.field_state_key == (
        "weather:sandstorm|terrain:electricterrain|"
        "ownhaz:spikes:2|opphaz:stealthrock:1"
    )
    assert snapshot.available_actions == (
        "move:rapidspin",
        "move:rapidspin:tera",
        "switch:dragonite",
    )
    assert snapshot.can_tera is True
    assert snapshot.tera_used is False
    assert snapshot.my_plan == "Preserve Great Tusk"
    assert snapshot.opponent_win_condition == "Gholdengo sweep"
    assert snapshot.experience_index == 7


def test_snapshot_fingerprint_ignores_identity_and_recency_metadata():
    a = make_snapshot(snapshot_id="a", battle_tag="battle-a", experience_index=1)
    b = make_snapshot(snapshot_id="b", battle_tag="battle-b", experience_index=99)
    assert a.fingerprint() == b.fingerprint()


@pytest.mark.parametrize(
    "field",
    ("matchup_key", "opponent_team_key", "field_state_key", "turn_bucket", "hp_bucket"),
)
def test_snapshot_from_dict_rejects_inconsistent_derived_keys(field):
    payload = make_snapshot().to_dict()
    payload[field] = "tampered"
    with pytest.raises(ValueError, match=f"snapshot {field} is inconsistent"):
        BattleMemorySnapshot.from_dict(payload)


def test_action_to_id_duck_types_battle_order():
    move_order = SimpleNamespace(
        order=SimpleNamespace(id="Tera Blast"),
        terastallize=True,
        dynamax=False,
    )
    switch_order = SimpleNamespace(
        order=SimpleNamespace(species="Ogerpon-Wellspring"),
        terastallize=False,
        dynamax=False,
    )
    assert action_to_id(move_order) == "move:terablast:tera"
    assert action_to_id(switch_order) == "switch:ogerponwellspring"


@pytest.mark.parametrize(
    ("action", "expected"),
    (
        ({"move": "U-turn", "switch": "Great Tusk"}, "move:uturn"),
        (
            {"move": "Tera Blast", "tera": True, "switch": "Great Tusk"},
            "move:terablast:tera",
        ),
        (
            {"dynamax": "Earthquake", "switch": "Great Tusk"},
            "move:earthquake:dynamax",
        ),
    ),
)
def test_action_to_id_matches_runtime_move_precedence(action, expected):
    assert action_to_id(action) == expected


@pytest.mark.parametrize(
    ("action_id", "response"),
    (
        ("move:earthquake", '{"move":"Earthquake"}'),
        ("move:earthquake", '{"move_name":"Earthquake"}'),
        ("switch:slowkinggalar", '{"switch":"Slowking-Galar"}'),
        ("switch:slowkinggalar", '{"switch_target":"Slowking-Galar"}'),
        ("move:terablast:tera", '{"terastallize":"terablast"}'),
        ("move:earthquake:dynamax", '{"dynamax":"earthquake"}'),
        (
            "move:uturn",
            '{"move":"uturn","switch":"greattusk"}',
        ),
    ),
)
def test_response_supports_runtime_action_semantics(action_id, response):
    assert json_source_action_id(response) == action_id


@pytest.mark.parametrize(
    ("action_id", "response"),
    (
        # The same base move without the required modifier is a conflict.
        ("move:terablast:tera", '{"move":"terablast"}'),
        ("move:terablast:tera", '{"dynamax":"terablast"}'),
        ("move:terablast", '{"terastallize":"terablast"}'),
        ("switch:dragonite", '{"move":"dragonite"}'),
        ("move:terablast:tera", "Use Tera Blast and Terastallize now."),
        ("move:terablast:tera", '{"terastallize":"protect"}'),
        (
            "move:terablast:tera",
            '{"move":"protect","hypothetical":{"terastallize":"terablast"}}',
        ),
        ("move:terablast:tera", '{"move":"terablast","tera":"false"}'),
        ("move:terablast:tera", '{"move":"terablast","tera":true}'),
        ("move:terablast:dynamax", '{"move":"terablast","dynamax":true}'),
    ),
)
def test_response_rejects_modifier_conflicts_and_absence(action_id, response):
    assert json_source_action_id(response) != action_id


def test_preview_response_uses_authoritative_raw_primary_or_critic_order():
    primary = {
        "order": "213456",
        "response": '{"team_order":"213456"}',
        "critic": None,
    }
    assert preview_response_supports_order(primary, 6)

    revised = {
        "order": "213456",
        "response": '{"team_order":"123456"}',
        "critic": {
            "applied": True,
            "revised_order": "213456",
            "critic_response": '{"revised_team_order":"213456"}',
        },
    }
    assert preview_response_supports_order(revised, 6)

    unchanged = {
        "order": "123456",
        "response": '{"team_order":"123456"}',
        "critic": {
            "applied": False,
            "revised_order": None,
            "critic_response": '{"consistent":true,"revised_team_order":null}',
        },
    }
    assert preview_response_supports_order(unchanged, 6)

    derived_only = {
        **revised,
        "critic": {
            "applied": True,
            "revised_order": "213456",
            "critic_response": '{"revised_order":"213456"}',
        },
    }
    assert not preview_response_supports_order(derived_only, 6)


@pytest.mark.parametrize(
    "preview",
    (
        {
            "order": "213456",
            "response": '{"team_order":"123456"}',
            "critic": {
                "applied": True,
                "revised_order": "312456",
                "critic_response": '{"revised_team_order":"213456"}',
            },
        },
        {
            "order": "123456",
            "response": '{"team_order":"123456"}',
            "critic": {
                "applied": False,
                "revised_order": "213456",
                "critic_response": '{"revised_team_order":"213456"}',
            },
        },
        {
            "order": "213456",
            "response": '{"team_order":"123456"}',
            "critic": {
                "applied": False,
                "revised_order": None,
                "critic_response": '{"consistent":true}',
            },
        },
        {
            "order": "123456",
            "response": '{"team_order":"123456"}',
            "critic": {
                "revised_order": None,
                "critic_response": '{"consistent":true}',
            },
        },
        {
            "order": "213456",
            "response": "not a team order",
            "critic": {
                "applied": True,
                "revised_order": "213456",
                "critic_response": '{"revised_team_order":"213456"}',
            },
        },
    ),
)
def test_preview_response_rejects_inconsistent_critic_fields(preview):
    assert not preview_response_supports_order(preview, 6)


def test_extended_trigger_requires_action_hazard_tera_and_plan():
    trigger = SkillTrigger(
        requires_legal_actions=frozenset({"move:rapidspin"}),
        requires_own_hazards=frozenset({"spikes"}),
        can_tera=True,
        tera_used=False,
        requires_plan=True,
        plan_terms=frozenset({"great tusk"}),
    )
    good = make_snapshot(
        hazards=("spikes:2",),
        available_actions=("move:rapidspin",),
        can_tera=True,
        tera_used=False,
        my_plan="Preserve Great Tusk for removal",
    )
    assert trigger.matches(good) == (True, 1.0)
    assert trigger.matches(replace(good, can_tera=False))[0] is False
    assert (
        trigger.matches(replace(good, own_hazards=(), hazards=(), field_state_key=""))[
            0
        ]
        is False
    )


def test_layers_and_shadow_retrieve_without_injection(tmp_path):
    write_store(
        str(tmp_path),
        skills=[make_skill(skill_id="skill")],
        guides=[make_guide(guide_id="guide")],
        episodes=[make_episode(episode_id="episode")],
    )
    snapshot = make_snapshot()

    shadow, _ = _service(tmp_path, mode="shadow", layers="both")
    context = shadow.retrieve(snapshot)
    assert context.rendered_context == ""
    assert context.injected is False
    assert context.retrieved_estimated_tokens > 0
    assert context.working_context.skill_ids == ("skill",)
    assert context.working_context.episode_ids == ("episode",)

    l4, _ = _service(tmp_path, layers=MemoryLayers.L4)
    l4_context = l4.retrieve(snapshot)
    assert l4_context.working_context.skill_ids == ()
    assert l4_context.working_context.episode_ids == ("episode",)

    l5, _ = _service(tmp_path, layers="l5")
    l5_context = l5.retrieve(snapshot)
    assert l5_context.working_context.skill_ids == ("skill",)
    assert l5_context.working_context.episode_ids == ()
    assert l5_context.working_context.guide_id is None

    none, _ = _service(tmp_path, layers="none")
    assert none.retrieve(snapshot).is_empty


def test_full_store_relevance_gate_precedes_top_k_and_recency_uses_index(tmp_path):
    unrelated = [
        make_episode(
            episode_id=f"unrelated-{i}",
            matchup_key_str=matchup_key("garchomp", "dragapult", "gen9ou"),
            experience_index=100 + i,
        )
        for i in range(12)
    ]
    old_exact = make_episode(
        episode_id="old-exact", experience_index=0, timestamp=9999999999.0
    )
    new_exact = make_episode(episode_id="new-exact", experience_index=20, timestamp=0.0)
    write_store(str(tmp_path), episodes=unrelated + [old_exact, new_exact])
    service, _ = _service(tmp_path, experience_index=30)
    context = service.retrieve(make_snapshot(experience_index=30))

    assert context.working_context.episode_ids[:2] == (
        "new-exact",
        "old-exact",
    )
    assert not any(
        episode_id.startswith("unrelated")
        for episode_id in context.working_context.episode_ids
    )


def test_rich_episode_renders_decision_correction_and_rejects_four_segments(tmp_path):
    source = make_snapshot(snapshot_id="rich-source")
    following = make_snapshot(snapshot_id="rich-next", turn=10)
    segment = DecisionSegment(
        segment_id="seg-1",
        turn=9,
        decision_index=0,
        matchup_key=matchup_key("greattusk", "gholdengo", "gen9ou"),
        public_snapshot=source.to_dict(),
        legal_action_ids=("move:rapidspin", "switch:kingambit"),
        actual_action_id="move:rapidspin",
        next_public_snapshot=following.to_dict(),
        mistake="spun into Good as Gold",
        correction="switch to Kingambit first",
        importance=1.0,
    )
    episode = make_episode(episode_id="rich", decision_segments=(segment,))
    write_store(str(tmp_path), episodes=[episode])
    service, _ = _service(tmp_path)
    rendered = service.retrieve(make_snapshot()).rendered_context
    assert "correction: switch to Kingambit first" in rendered

    with pytest.raises(ValueError, match="at most 3"):
        replace(
            episode,
            decision_segments=(segment, segment, segment, segment),
        )


def test_probation_or_evolved_skill_gets_one_exploration_slot(tmp_path):
    seeds = [
        make_skill(
            skill_id=f"seed-{i}",
            priority=100 - i,
            usage_count=1,
            source="seed",
        )
        for i in range(4)
    ]
    probation = make_skill(
        skill_id="probation",
        priority=0.01,
        usage_count=1,
        source="live",
        status="probation",
    )
    write_store(str(tmp_path), skills=seeds + [probation])
    service, _ = _service(tmp_path, layers="l5")
    ids = service.retrieve(make_snapshot()).working_context.skill_ids
    assert len(ids) == 3
    assert "probation" in ids


def test_probation_exploration_slot_survives_token_trimming(tmp_path):
    long_policy = " ".join(["position carefully"] * 250)
    seeds = [
        make_skill(
            skill_id=f"seed-{i}",
            priority=100 - i,
            usage_count=1,
            source="seed",
            content=long_policy,
        )
        for i in range(3)
    ]
    probation = make_skill(
        skill_id="probation",
        priority=0.01,
        usage_count=1,
        source="live",
        status="probation",
        content=long_policy,
    )
    write_store(str(tmp_path), skills=seeds + [probation])
    service, _ = _service(tmp_path, layers="l5")
    context = service.retrieve(make_snapshot()).working_context
    assert "probation" in context.skill_ids
    assert context.skill_ids[0] == "probation"


def test_strict_schema_expected_hash_and_mutation_checks(tmp_path):
    skill = make_skill(skill_id="v2")
    write_store(str(tmp_path), skills=[skill])
    service, store_hash = _service(tmp_path, expected_hash=None)
    assert service.verify_store_unchanged() is True

    with pytest.raises(StoreHashMismatchError):
        _service(tmp_path, expected_hash="not-the-store-hash")

    write_store(
        str(tmp_path), skills=[replace(skill, policy="changed", content="changed")]
    )
    with pytest.raises(StoreMutationError):
        service.verify_store_unchanged()
    assert service.retrieve(make_snapshot()).failopen is True

    v1_provenance = Provenance(
        schema_version=1,
        format="pokechamp-memory-v1",
        source="seed",
    )
    write_store(
        str(tmp_path),
        skills=[replace(skill, provenance=v1_provenance)],
    )
    with pytest.raises(StoreSchemaError):
        _service(tmp_path)

    with pytest.raises(StoreSchemaError, match="requires non-symlink regular"):
        _service(tmp_path / "missing")

    with pytest.raises(ValueError, match="experience_index must be non-negative"):
        _service(tmp_path, experience_index=-1)


def test_strict_store_rejects_reverse_miskeyed_guide(tmp_path):
    reverse = make_guide(
        matchup_key_str=matchup_key("kingambit", "dragonite", "gen9ou")
    )
    write_store(str(tmp_path), guides=[reverse])
    guides_path = tmp_path / "guides.json"
    data = orjson.loads(guides_path.read_bytes())
    data[matchup_key("dragonite", "kingambit", "gen9ou")] = data.pop(
        reverse.matchup_key
    )
    guides_path.write_bytes(orjson.dumps(data))
    with pytest.raises(StoreSchemaError, match="outer/record key mismatch"):
        _service(tmp_path)


def test_strict_store_rejects_nested_episode_oracle_field(tmp_path):
    episode = make_episode(episode_id="leaky")
    record = episode.to_dict()
    record["decision_segments"][0]["next_public_snapshot"]["oracle_damage_range"] = [
        10,
        20,
    ]
    write_store(str(tmp_path))
    (tmp_path / "episodes.jsonl").write_bytes(orjson.dumps(record) + b"\n")
    with pytest.raises(StoreSchemaError, match="forbidden fields"):
        _service(tmp_path)


def test_strict_store_rejects_legacy_result_only_episode(tmp_path):
    result_only = make_episode(episode_id="legacy-result-only", decision_segments=())
    write_store(str(tmp_path), episodes=[result_only])
    with pytest.raises(StoreSchemaError, match="requires 1..3 decision segments"):
        _service(tmp_path)


def test_trimmed_guide_does_not_leave_false_hit_metadata():
    trimmed = trim_working_context(
        WorkingContext(
            matchup_guide_hints=("- A guide sentence that cannot fit.",),
            guide_id="guide-1",
            guide_score=0.9,
        ),
        ceiling=0,
    )
    assert trimmed.matchup_guide_hints == ()
    assert trimmed.guide_id is None
    assert trimmed.guide_score == 0.0


def test_public_info_mask_matches_v2_contract():
    assert PublicInfoMask().to_string() == PUBLIC_INFO_MASK_DEFAULT


def test_store_hash_ignores_wall_clock_but_not_memory_content(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    write_store(str(first), episodes=[make_episode(timestamp=1.0)])
    write_store(str(second), episodes=[make_episode(timestamp=999999.0)])
    assert compute_store_hash(str(first)) == compute_store_hash(str(second))

    write_store(
        str(second),
        episodes=[make_episode(timestamp=999999.0, terminal_reason="different")],
    )
    assert compute_store_hash(str(first)) != compute_store_hash(str(second))


def test_decision_telemetry_distinguishes_proposal_execution_and_fallback(tmp_path):
    store = tmp_path / "store"
    telemetry = tmp_path / "telemetry"
    write_store(str(store))
    service, _ = open_read_only_memory_service(
        str(store),
        telemetry_dir=str(telemetry),
        model="test",
        prompt_algo="react",
    )
    snapshot = make_snapshot()
    context = service.retrieve(snapshot)
    assert service.record_decision(
        snapshot,
        context,
        raw_action={"move": "Earthquake"},
        executed_action_id="switch:dragonite",
        action_legal=False,
        fallback_used=True,
        fallback_reason="illegal proposal",
        prompt_hash="prompt-sha",
    )
    rows = TelemetryStore(str(telemetry / "decisions.jsonl")).read_all()
    assert len(rows) == 1
    row = rows[0]
    assert row.proposed_action_id == "move:earthquake"
    assert row.actual_action_id == "switch:dragonite"
    assert row.parse_valid is True
    assert row.legal is False
    assert row.fallback_used is True
    assert row.fallback_reason == "illegal proposal"
    assert row.prompt_hash == "prompt-sha"


def test_v2_constants_are_published():
    assert SCHEMA_VERSION == 2
    assert MEMORY_FORMAT == "pokechamp-memory-v2"
