"""Regression tests for symmetric, fail-closed damage calculations."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from poke_env.data import GenData
from poke_env.environment.move import Move
from poke_env.environment.pokemon_type import PokemonType

from pokechamp.battle_tools import (
    BattleContext,
    calculate_damage,
    set_battle_context,
)


def _pokemon(species: str, moves: tuple[str, ...], *, active: bool) -> MagicMock:
    types = {
        "Slowking-Galar": (PokemonType.POISON, PokemonType.PSYCHIC),
        "Arbok": (PokemonType.POISON, None),
        "Raging-Bolt": (PokemonType.ELECTRIC, PokemonType.DRAGON),
        "Landorus-Therian": (PokemonType.GROUND, PokemonType.FLYING),
        "Gholdengo": (PokemonType.STEEL, PokemonType.GHOST),
        "Zamazenta": (PokemonType.FIGHTING, None),
    }
    mon = MagicMock()
    mon.species = species
    mon.moves = {move: Move(move, gen=9) for move in moves}
    mon.active = active
    mon.fainted = False
    mon.current_hp_fraction = 1.0
    mon.type_1, mon.type_2 = types[species]
    mon.terastallized = False
    mon.item = None
    mon.ability = None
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
    sim.gen = GenData.from_gen(9)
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


def test_ruination_is_a_supported_fixed_damage_attack_not_a_status_move() -> None:
    ctx, player, _opponent = _context(opponent_moves=("ruination",))
    player.current_hp_fraction = 0.56

    result = _invoke(move_name="ruination", attacker_side="opponent")

    assert result["calculation_status"] == "success"
    assert result["attacker_side"] == "opponent"
    assert result["defender_side"] == "player"
    assert result["defender_hp_before"] == "56%"
    assert result["defender_hp_after"] == "28%"
    assert result["hp_lost"] == "28%"
    assert result["turns_to_ko"] is None
    assert result["damage_mechanic"] == "halves_defender_current_hp"
    ctx.sim.calculate_remaining_hp.assert_not_called()


def test_super_fang_still_respects_type_immunity() -> None:
    ctx, _player, opponent = _context(opponent_moves=("superfang",))
    gholdengo = _pokemon("Gholdengo", ("shadowball",), active=True)
    ctx.active_pokemon = gholdengo
    ctx.battle.team["p1a"] = gholdengo

    result = _invoke(move_name="superfang", attacker_side="opponent")

    assert result["calculation_status"] == "success"
    assert result["defender_hp_before"] == "100%"
    assert result["defender_hp_after"] == "100%"
    assert result["hp_lost"] == "0%"
    assert result["turns_to_ko"] is None
    assert result["immunity"] is True
    assert result["immunity_source"] == "local_type_chart"
    assert opponent.species == "Arbok"
    ctx.sim.calculate_remaining_hp.assert_not_called()


def test_status_move_remains_rejected_even_when_its_base_power_is_zero() -> None:
    ctx, _player, _opponent = _context(player_moves=("stealthrock",))

    result = _invoke(move_name="stealthrock")

    assert result["calculation_status"] == "error"
    assert "status move" in result["error"]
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


def test_type_immunity_is_zero_damage_not_local_sim_minimum_one() -> None:
    ctx, _player, _opponent = _context()
    gholdengo = _pokemon("Gholdengo", ("shadowball",), active=False)
    zamazenta = _pokemon("Zamazenta", ("closecombat",), active=True)
    ctx.battle.team["p1b"] = gholdengo
    ctx.battle.opponent_team["p2a"] = zamazenta
    ctx.opponent_pokemon = zamazenta
    ctx.sim.calculate_remaining_hp.return_value = (100, 99, True, True, 315.0)

    result = _invoke(
        move_name="closecombat",
        attacker_side="opponent",
        source_species="zamazenta",
        target_species="gholdengo",
    )

    assert result["calculation_status"] == "success"
    assert result["hp_lost"] == "0%"
    assert result["defender_hp_after"] == "100%"
    assert result["turns_to_ko"] is None
    assert result["immunity"] is True
    assert result["immunity_source"] == "local_type_chart"


def test_terastallized_defender_uses_live_defensive_type() -> None:
    ctx, _player, _opponent = _context()
    gholdengo = _pokemon("Gholdengo", ("shadowball",), active=False)
    gholdengo.terastallized = True
    gholdengo._terastallized_type = PokemonType.NORMAL
    zamazenta = _pokemon("Zamazenta", ("closecombat",), active=True)
    ctx.battle.team["p1b"] = gholdengo
    ctx.battle.opponent_team["p2a"] = zamazenta
    ctx.opponent_pokemon = zamazenta
    ctx.sim.calculate_remaining_hp.return_value = (100, 40, True, True, 2.0)

    result = _invoke(
        move_name="closecombat",
        attacker_side="opponent",
        source_species="zamazenta",
        target_species="gholdengo",
    )

    assert result["hp_lost"] == "60%"
    assert "immunity" not in result


def test_hp_lost_is_delta_from_current_hp_not_from_full_hp() -> None:
    ctx, _player, opponent = _context()
    opponent.current_hp_fraction = 0.5
    ctx.sim.calculate_remaining_hp.return_value = (100, 20, True, True, 1.0)

    result = _invoke(move_name="psychic")

    assert result["defender_hp_before"] == "50%"
    assert result["defender_hp_after"] == "20%"
    assert result["hp_lost"] == "30%"


def test_oracle_damage_is_subtracted_from_current_hp() -> None:
    ctx, _player, opponent = _context()
    opponent.current_hp_fraction = 0.5
    ctx.sim.enable_showdown_oracle = True
    ctx.sim.calculate_remaining_hp.return_value = (100, 25, True, True, 1.0)
    outcome = {
        "type": "psychic",
        "base_power": 90,
        "effectiveness_multiplier": 1.0,
        "damage_pct_median": 30.0,
        "damage_pct_min": 28.0,
        "damage_pct_max": 32.0,
        "ko": {"ohko_chance": 0.0, "twohko_chance": 1.0},
    }

    with patch(
        "pokechamp.battle_tools._resolve_move_outcome_via_oracle",
        return_value=outcome,
    ):
        result = _invoke(move_name="psychic")

    assert result["defender_hp_before"] == "50%"
    assert result["defender_hp_after"] == "20%"
    assert result["hp_lost"] == "30%"
