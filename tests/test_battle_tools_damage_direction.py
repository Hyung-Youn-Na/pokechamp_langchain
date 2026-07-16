"""Regression tests for symmetric, fail-closed damage calculations."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from poke_env.environment.move import Move

from pokechamp.battle_tools import (
    BattleContext,
    calculate_damage,
    set_battle_context,
)


def _pokemon(species: str, moves: tuple[str, ...], *, active: bool) -> MagicMock:
    mon = MagicMock()
    mon.species = species
    mon.moves = {move: Move(move, gen=9) for move in moves}
    mon.active = active
    mon.fainted = False
    return mon


def _context(
    *,
    player_moves: tuple[str, ...] = ("psychic",),
    opponent_moves: tuple[str, ...] = ("gunkshot",),
) -> tuple[BattleContext, MagicMock, MagicMock]:
    player = _pokemon("Slowking-Galar", player_moves, active=True)
    opponent = _pokemon("Arbok", opponent_moves, active=True)
    player_bench = _pokemon("Raging-Bolt", ("thunderbolt",), active=False)
    opponent_bench = _pokemon("Landorus-Therian", ("earthquake",), active=False)
    battle = MagicMock()
    battle.team = {"p1a": player, "p1b": player_bench}
    battle.opponent_team = {"p2a": opponent, "p2b": opponent_bench}
    sim = MagicMock()
    sim.gen.gen = 9
    sim.enable_showdown_oracle = False
    sim.calculate_remaining_hp.return_value = (100, 55, True, True, 1.8)
    sim.get_opponent_current_moves.return_value = ([], [])
    ctx = BattleContext(
        sim=sim,
        battle=battle,
        active_pokemon=player,
        opponent_pokemon=opponent,
    )
    set_battle_context(ctx)
    return ctx, player, opponent


def _invoke(**kwargs: object) -> dict:
    return json.loads(calculate_damage.invoke(kwargs))


def test_default_call_remains_player_to_opponent() -> None:
    ctx, player, opponent = _context()

    result = _invoke(move_name="psychic")

    assert result["calculation_status"] == "success"
    assert result["attacker_side"] == "player"
    assert result["defender_side"] == "opponent"
    assert result["attacker"] == "Slowking-Galar"
    assert result["defender"] == "Arbok"
    assert result["move_knowledge"] == "known_player_move"
    call = ctx.sim.calculate_remaining_hp.call_args.kwargs
    assert call["p1"] is player
    assert call["p2"] is opponent
    assert call["team"] is ctx.battle.team
    assert call["opp_team"] is ctx.battle.opponent_team


def test_opponent_attack_uses_opponent_as_attacker_and_player_as_defender() -> None:
    ctx, player, opponent = _context()

    result = _invoke(
        move_name="gunkshot",
        attacker_side="opponent",
        source_species="arbok",
        target_species="slowkinggalar",
    )

    assert result["calculation_status"] == "success"
    assert result["direction_validated"] is True
    assert result["attacker_side"] == "opponent"
    assert result["defender_side"] == "player"
    assert result["attacker"] == "Arbok"
    assert result["defender"] == "Slowking-Galar"
    assert result["move_knowledge"] == "confirmed_opponent_move"
    assert result["evidence_role"] == "computed_current_state"
    call = ctx.sim.calculate_remaining_hp.call_args.kwargs
    assert call["p1"] is opponent
    assert call["p2"] is player
    assert call["team"] is ctx.battle.opponent_team
    assert call["opp_team"] is ctx.battle.team


def test_old_ambiguous_gunkshot_call_errors_instead_of_reversing_direction() -> None:
    ctx, _player, _opponent = _context()

    result = _invoke(move_name="gunkshot", target_species="slowkinggalar")

    assert result["calculation_status"] == "error"
    assert result["attacker_side"] == "player"
    assert "not found on the opponent side" in result["error"]
    assert "no fallback was used" in result["error"]
    ctx.sim.calculate_remaining_hp.assert_not_called()


def test_predicted_opponent_move_is_computed_but_labeled_advisory() -> None:
    ctx, _player, _opponent = _context(opponent_moves=())
    ctx.sim.get_opponent_current_moves.return_value = ([], ["gunkshot"])

    result = _invoke(move_name="gunkshot", attacker_side="opponent")

    assert result["calculation_status"] == "success"
    assert result["move_knowledge"] == "predicted_opponent_move"
    assert result["evidence_role"] == "advisory_scenario"
    assert result["scenario_assumptions"] == ["opponent_move_unrevealed"]
    assert "not revealed" in result["prediction_note"]


def test_unconfirmed_and_unpredicted_opponent_move_is_rejected() -> None:
    ctx, _player, _opponent = _context(opponent_moves=())

    result = _invoke(move_name="gunkshot", attacker_side="opponent")

    assert result["calculation_status"] == "error"
    assert "neither confirmed nor predicted" in result["error"]
    ctx.sim.calculate_remaining_hp.assert_not_called()


def test_player_move_must_exist_on_selected_attacker() -> None:
    ctx, _player, _opponent = _context()

    result = _invoke(move_name="gunkshot")

    assert result["calculation_status"] == "error"
    assert "does not know move" in result["error"]
    ctx.sim.calculate_remaining_hp.assert_not_called()


def test_player_bench_source_retains_switch_cost_and_strict_species() -> None:
    ctx, _player, opponent = _context()

    result = _invoke(
        move_name="thunderbolt",
        source_species="ragingbolt",
        target_species="arbok",
    )

    assert result["attacker"] == "Raging-Bolt"
    assert result["defender"] == "Arbok"
    assert result["attacker_location"] == "bench"
    assert result["scenario_assumptions"] == ["player_switch_required"]
    assert "Switching to Raging-Bolt" in result["switch_cost_note"]
    assert ctx.sim.calculate_remaining_hp.call_args.kwargs["p2"] is opponent


def test_explicit_species_on_wrong_side_never_falls_back() -> None:
    ctx, _player, _opponent = _context()

    result = _invoke(
        move_name="gunkshot",
        attacker_side="opponent",
        source_species="slowkinggalar",
    )

    assert result["calculation_status"] == "error"
    assert "not found on the opponent side" in result["error"]
    ctx.sim.calculate_remaining_hp.assert_not_called()
