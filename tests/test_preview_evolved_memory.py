"""Lead-selection coverage for the evolvable L4/L5 memory surface."""

from __future__ import annotations

import json
import hashlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from pokechamp.langchain_player import LangChainPlayer
from pokechamp.memory import (
    BattleEpisode,
    BattleMemoryContext,
    BattleMemorySnapshot,
    DecisionSegment,
    MemoryLayers,
    OracleLeakError,
    PREVIEW_OPPONENT_DESCRIPTOR_FIELDS,
    SkillTrigger,
    WorkingContext,
    build_preview_memory_snapshot,
    build_provenance,
    preview_matchup_key,
    query_for_decision,
)


class _Type:
    def __init__(self, name: str) -> None:
        self.name = name


class _OwnMon:
    def __init__(self, species: str) -> None:
        self.species = species
        self.type_1 = _Type("NORMAL")
        self.type_2 = None
        self.base_stats = {"hp": 80, "spe": 100}
        self.ability = "knownability"
        self.item = "knownitem"
        self.moves = {"knownmove": SimpleNamespace(id="knownmove")}


class _OpponentMon:
    def __init__(self, species: str) -> None:
        self.species = species
        self.type_1 = _Type("DARK")
        self.type_2 = _Type("STEEL")
        self.base_stats = {"hp": 100, "atk": 120}
        self.possible_abilities = ["Ability B", "Ability A"]

    @property
    def ability(self):
        raise AssertionError("preview snapshot inspected exact opponent ability")

    @property
    def item(self):
        raise AssertionError("preview snapshot inspected opponent item")

    @property
    def moves(self):
        raise AssertionError("preview snapshot inspected opponent moves")

    @property
    def terastallized(self):
        raise AssertionError("preview snapshot inspected opponent Tera")


def _battle(tag: str = "battle-preview"):
    return SimpleNamespace(
        battle_tag=tag,
        team={
            "p1": _OwnMon("Great Tusk"),
            "p2": _OwnMon("Gholdengo"),
            "p3": _OwnMon("Dragonite"),
            "p4": _OwnMon("Kingambit"),
            "p5": _OwnMon("Rotom-Wash"),
            "p6": _OwnMon("Rillaboom"),
        },
        _teampreview_opponent_team=[
            _OpponentMon("Gliscor"),
            _OpponentMon("Iron Valiant"),
            _OpponentMon("Samurott-Hisui"),
            _OpponentMon("Dragapult"),
            _OpponentMon("Slowking-Galar"),
            _OpponentMon("Zamazenta"),
        ],
    )


def _snapshot():
    return build_preview_memory_snapshot(
        _battle(),
        "gen9ou",
        build_provenance(model="test"),
        snapshot_id="preview-snapshot",
        timestamp=1.0,
        experience_index=7,
    )


def test_preview_snapshot_is_turn_zero_directed_and_hidden_info_safe():
    snapshot = _snapshot()

    assert snapshot.turn == 0
    assert snapshot.decision_index == 0
    assert snapshot.decision_type == "lead"
    assert snapshot.matchup_key == preview_matchup_key(
        snapshot.preview_own_species,
        snapshot.preview_opponent_species,
        "gen9ou",
    )
    assert snapshot.revealed_opponent_species == snapshot.preview_opponent_species
    assert snapshot.available_actions == tuple(
        sorted(
            (
                "lead:dragonite",
                "lead:gholdengo",
                "lead:greattusk",
                "lead:kingambit",
                "lead:rillaboom",
                "lead:rotomwash",
            )
        )
    )
    assert snapshot.preview_own_species[0] == "Great Tusk"
    assert snapshot.preview_own_team[0]["item"] == "knownitem"
    assert snapshot.preview_own_team[0]["moves"] == ("knownmove",)
    assert set(snapshot.preview_opponent_team[0]) == set(
        PREVIEW_OPPONENT_DESCRIPTOR_FIELDS
    )
    assert snapshot.preview_opponent_team[0]["possible_abilities"] == (
        "Ability A",
        "Ability B",
    )


def test_preview_snapshot_round_trip_and_descriptor_tamper_fail_closed():
    snapshot = _snapshot()
    assert BattleMemorySnapshot.from_dict(snapshot.to_dict()) == snapshot

    tampered = snapshot.to_dict()
    tampered["preview_opponent_team"][0]["item"] = "choiceband"
    with pytest.raises(OracleLeakError):
        BattleMemorySnapshot.from_dict(tampered)


def test_preview_skill_roster_triggers_support_all_and_any_semantics():
    snapshot = _snapshot()
    matching = SkillTrigger(
        decision_type="lead",
        requires_own_team_species=frozenset({"Great Tusk", "Gholdengo"}),
        requires_any_opponent_team_species=frozenset({"Dragonite", "Iron Valiant"}),
    )
    missing_all = SkillTrigger(
        decision_type="lead",
        requires_opponent_team_species=frozenset({"Gliscor", "Dragonite"}),
    )

    assert matching.matches(snapshot) == (True, 1.0)
    assert missing_all.matches(snapshot) == (False, 0.0)


class _Episodes:
    def __init__(self, episodes):
        self.episodes = episodes

    def query(self, **kwargs):
        return list(self.episodes)


class _Guides:
    def get(self, key):
        return None


class _Skills:
    def query(self, *args, **kwargs):
        return []


def _episode(snapshot, segment_snapshot, episode_id):
    segment = DecisionSegment(
        segment_id=f"{episode_id}-segment",
        turn=int(segment_snapshot.get("turn", 0)),
        decision_index=int(segment_snapshot.get("decision_index", 0)),
        matchup_key=str(segment_snapshot.get("matchup_key", "")),
        public_snapshot=segment_snapshot,
        legal_action_ids=("lead:greattusk",),
        actual_action_id="lead:greattusk",
        battle_outcome="win",
        correction="Prefer the sturdy anti-lead.",
        importance=1.0,
    )
    return BattleEpisode(
        episode_id=episode_id,
        battle_tag=f"battle-{episode_id}",
        battle_format="gen9ou",
        matchup_key=snapshot.matchup_key,
        opponent_team_key=snapshot.opponent_team_key,
        decision_count=1,
        turns=20,
        won=True,
        terminal_reason="win",
        decision_segments=(segment,),
        experience_index=7,
        provenance=build_provenance(model="test"),
    )


def test_preview_l4_relevance_uses_only_lead_segments_and_roster_jaccard():
    snapshot = _snapshot()
    lead_public = snapshot.to_dict()
    nonlead_public = dict(lead_public)
    nonlead_public["decision_type"] = "normal_move"
    lead_episode = _episode(snapshot, lead_public, "lead-ep")
    nonlead_episode = _episode(snapshot, nonlead_public, "nonlead-ep")

    context = query_for_decision(
        snapshot,
        _Episodes([nonlead_episode, lead_episode]),
        _Guides(),
        _Skills(),
        layers=MemoryLayers.L4,
    )

    assert context.episode_ids == ("lead-ep",)


class _Backend:
    model_spec = "openai:test"
    prompt_tokens = 0
    completion_tokens = 0

    def __init__(self) -> None:
        self.calls = []

    def get_LLM_action(self, **kwargs):
        self.calls.append(dict(kwargs))
        return (
            '{"team_order":"213456","my_plan":"plan",' '"opp_win_condition":"threat"}',
            False,
            "",
        )


class _MemoryService:
    def __init__(self, rendered_context: str) -> None:
        self.provenance = build_provenance(model="test")
        self.experience_index = 0
        self.rendered_context = rendered_context
        self.reset_count = 0
        self.retrieved = []
        self.recorded = []
        self.accumulated = []

    def per_battle_telemetry_reset(self):
        self.reset_count += 1

    def retrieve(self, snapshot):
        self.retrieved.append(snapshot)
        return BattleMemoryContext(
            working_context=WorkingContext(
                skill_hints=("- **Lead lesson**: preserve momentum.",),
                skill_ids=("lead-skill",),
                skill_scores=(1.0,),
            ),
            rendered_context=self.rendered_context,
            snapshot_id=snapshot.snapshot_id,
            decision_type="lead",
            estimated_tokens=len(self.rendered_context) // 4,
            retrieved_estimated_tokens=10,
            mode="read_only" if self.rendered_context else "shadow",
            layers="both",
            injected=bool(self.rendered_context),
        )

    def record_decision(self, snapshot, context, **kwargs):
        self.recorded.append((snapshot, context, kwargs))
        return True

    def per_battle_telemetry_accumulate(self, context):
        self.accumulated.append(context)


def _player(tmp_path, service):
    player = LangChainPlayer.__new__(LangChainPlayer)
    player.enable_llm_lead_selection = True
    player.preview_llm = _Backend()
    player.llm = SimpleNamespace(prompt_tokens=0, completion_tokens=0)
    player._critic_backend = None
    player._memory_service = service
    player._memory_accounting_battle_tag = None
    player._battle_memory = {}
    player._own_pack_latest = None
    player._preview_status_by_battle = {}
    player._preview_retry_by_battle = {}
    player.memory_retrieval_attempts = 0
    player.memory_retrieval_errors = 0
    player.memory_telemetry_errors = 0
    player._max_tokens = 8192
    player._format = "gen9ou"
    player.log_dir = str(tmp_path)
    player.random_teampreview = lambda battle: "/team 654321"
    player._format_lead_selection_data = lambda own, opp: {}
    player._create_lead_selection_prompt = lambda data: "preview prompt"
    player._render_role_balance_brief = lambda memory: "role brief"
    player._render_preview_analysis = lambda *args: "preview analysis"
    player._preview_trace_extra = lambda critic: {}
    player._run_preview_critic = lambda *args: None
    return player


def _run_preview(player, battle):
    with (
        patch("pokechamp.langchain_player.refresh_own_team_roles"),
        patch("pokechamp.langchain_player.refresh_team_roles"),
        patch("pokechamp.langchain_player.predict_opp_leads", return_value=[]),
        patch("pokechamp.langchain_player.gather_preview_strategy", return_value={}),
    ):
        return player.teampreview(battle)


def test_shadow_keeps_off_prompt_identical_and_read_only_prepends_memory(tmp_path):
    battle = _battle()
    off = _player(tmp_path / "off", None)
    shadow_service = _MemoryService("")
    shadow = _player(tmp_path / "shadow", shadow_service)
    read_service = _MemoryService("## Skills\n- lead lesson\n\n")
    read_only = _player(tmp_path / "read", read_service)

    assert _run_preview(off, battle) == "/team 213456"
    assert _run_preview(shadow, battle) == "/team 213456"
    assert _run_preview(read_only, battle) == "/team 213456"

    off_prompt = off.preview_llm.calls[0]["user_prompt"]
    shadow_prompt = shadow.preview_llm.calls[0]["user_prompt"]
    read_prompt = read_only.preview_llm.calls[0]["user_prompt"]
    assert shadow_prompt == off_prompt
    assert read_prompt == "## Skills\n- lead lesson\n\n" + off_prompt
    expected_hash = hashlib.sha256(
        (LangChainPlayer._PREVIEW_SYSTEM_PROMPT + "\n\0\n" + read_prompt).encode(
            "utf-8"
        )
    ).hexdigest()
    assert read_service.recorded[0][2]["prompt_hash"] == expected_hash

    assert shadow_service.reset_count == 1
    assert len(shadow_service.recorded) == 1
    snapshot, _, kwargs = shadow_service.recorded[0]
    assert snapshot.decision_type == "lead"
    assert kwargs["executed_action_id"] == "lead:gholdengo"
    assert kwargs["raw_action"] == {"lead": "Gholdengo"}
    assert len(shadow_service.accumulated) == 1

    record = json.loads(
        (tmp_path / "shadow" / "preview_llm_log.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()[0]
    )
    assert record["system_prompt"] == LangChainPlayer._PREVIEW_SYSTEM_PROMPT
    assert record["memory_decision"]["decision_type"] == "lead"
    assert record["memory_decision"]["actual_action_id"] == "lead:gholdengo"


def test_preview_and_first_choose_move_share_one_accounting_reset(tmp_path):
    service = _MemoryService("")
    player = _player(tmp_path, service)
    battle = _battle("same-battle")
    assert _run_preview(player, battle) == "/team 213456"
    assert player.memory_retrieval_attempts == 1

    player._last_battle_tag = ""
    player.prompt_algo = "react"
    player.llm_call_count = 99
    player.json_parse_failures = 99
    player.action_fallbacks = 99
    player.in_turn_prompt_tokens = 99
    player.in_turn_completion_tokens = 99
    player.graph_invocation_errors = 99
    player._run_langgraph_agent = lambda current, algo: "chosen"

    assert player.choose_move(battle) == "chosen"
    assert service.reset_count == 1
    assert player.memory_retrieval_attempts == 1
