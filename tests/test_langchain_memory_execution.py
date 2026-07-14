"""Execution-path telemetry required by the external evolution worker."""

from __future__ import annotations

from types import SimpleNamespace

from pokechamp.battle_memory import BattleMemory
from pokechamp.langchain_player import LangChainPlayer
from pokechamp.memory import TelemetryStore, open_read_only_memory_service

from .memory_helpers import make_skill, write_store


def test_single_move_with_tera_or_dynamax_is_not_deterministic():
    plain = SimpleNamespace(can_tera=False, can_dynamax=False)
    tera = SimpleNamespace(can_tera=True, can_dynamax=False)
    dynamax = SimpleNamespace(can_tera=False, can_dynamax=True)

    assert LangChainPlayer._has_gimmick_choice(plain) is False
    assert LangChainPlayer._has_gimmick_choice(tera) is True
    assert LangChainPlayer._has_gimmick_choice(dynamax) is True

    player = LangChainPlayer.__new__(LangChainPlayer)
    player._memory_service = None
    assert player._requires_gimmick_decision(tera) is False
    player._memory_service = object()
    assert player._requires_gimmick_decision(tera) is True


def test_memory_mode_rejects_unavailable_action_variant():
    move = SimpleNamespace(id="earthquake")
    normal = SimpleNamespace(order=move, terastallize=False, dynamax=False)
    illegal_tera = SimpleNamespace(order=move, terastallize=True, dynamax=False)
    snapshot = SimpleNamespace(available_actions=("move:earthquake",))

    assert LangChainPlayer._order_is_available_in_snapshot(normal, snapshot) is True
    assert (
        LangChainPlayer._order_is_available_in_snapshot(illegal_tera, snapshot) is False
    )
    # Memory-off intentionally retains the original action path.
    assert LangChainPlayer._order_is_available_in_snapshot(illegal_tera, None) is True


def test_deterministic_single_action_is_recorded_without_skill_exposure(tmp_path):
    store = tmp_path / "store"
    telemetry = tmp_path / "telemetry"
    write_store(str(store), skills=[make_skill(skill_id="would-match")])
    service, _ = open_read_only_memory_service(
        str(store),
        telemetry_dir=str(telemetry),
        model="test",
        prompt_algo="react",
        experience_index=4,
    )

    player = LangChainPlayer.__new__(LangChainPlayer)
    player._memory_service = service
    player._battle_memory = {
        "battle-deterministic": BattleMemory(
            my_plan="preserve Dragonite",
            opp_win_condition="Kingambit endgame",
        )
    }
    player._decision_counts = {}
    player._last_decision_turn = {}
    player.memory_telemetry_errors = 0
    player._format = "gen9ou"

    move = SimpleNamespace(id="earthquake")
    active = SimpleNamespace(
        species="Great Tusk", current_hp_fraction=0.8, fainted=False
    )
    opponent = SimpleNamespace(species="Kingambit", moves={}, ability=None)
    battle = SimpleNamespace(
        battle_tag="battle-deterministic",
        turn=8,
        teampreview=False,
        force_switch=False,
        active_pokemon=active,
        opponent_active_pokemon=opponent,
        opponent_team={},
        team={"active": active},
        weather={},
        fields={},
        side_conditions={},
        opponent_side_conditions={},
        available_moves=[move],
        available_switches=[],
        can_tera=False,
        can_dynamax=False,
    )
    order = SimpleNamespace(order=move, terastallize=False, dynamax=False)

    player._record_deterministic_memory_decision(battle, order, "single_legal_move")

    rows = TelemetryStore(str(telemetry / "decisions.jsonl")).read_all()
    assert len(rows) == 1
    assert rows[0].actual_action_id == "move:earthquake"
    assert rows[0].proposed_action_id == "move:earthquake"
    assert rows[0].legal is True
    assert rows[0].parse_valid is True
    assert rows[0].fallback_used is False
    assert rows[0].experience_index == 4
    assert rows[0].retrieved_skill_ids == ()
    assert service.per_battle_telemetry_summary()["memory_decisions_total"] == 1
