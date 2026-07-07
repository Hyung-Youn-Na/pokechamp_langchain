from typing import Dict, List
import numpy as np
from poke_env.environment.battle import Battle
from poke_env.environment.move import Move
from poke_env.environment.move_category import MoveCategory
from poke_env.environment.pokemon import Pokemon
from poke_env.environment.side_condition import SideCondition
from poke_env.player.local_simulation import LocalSim, move_type_damage_wrapper
from poke_env.player.battle_order import DefaultBattleOrder
from pokechamp.dynamic_move import (
    resolve_dynamic_type,
    resolve_dynamic_power,
    resolve_dynamic_priority,
    format_dynamic_info,
)

# ---------------------------------------------------------------------------
# Dynamic flag annotation helpers
# ---------------------------------------------------------------------------

# Mapping from flag key to concise display text (max 30 chars each)
_FLAG_DISPLAY_TEXT: Dict[str, str] = {
    "onModifyType": "[dynamic type]",
    "willCrit": "[always crits]",
    "hasCrashDamage": "[crash damage on miss]",
    "mindBlownRecoil": "[costs 50% HP]",
    "onTryImmunity": "[conditional use]",
    "onModifyTarget": "[retargeted]",
    "onModifyPriority": "[dynamic priority]",
}


def get_flag_annotations(move: Move) -> List[str]:
    """Return a list of concise flag annotation strings for a move.

    Only returns annotations for the 7 dynamic flags. Other flags in
    Move.flags are ignored.
    """
    annotations = []
    flags = move.flags
    for flag_key, text in _FLAG_DISPLAY_TEXT.items():
        if flag_key in flags:
            annotations.append(text)
    return annotations


def format_flag_text(move: Move) -> str:
    """Return a single concatenated string of flag annotations for a move.

    Returns empty string if the move has no dynamic flags.
    """
    annotations = get_flag_annotations(move)
    if annotations:
        return " " + " ".join(annotations)
    return ""


# ---------------------------------------------------------------------------
# Dynamic move calculation helpers for prompt integration
# ---------------------------------------------------------------------------


def _normalize_terrain(fields):
    """Extract the active terrain name from a fields dict, or None."""
    if fields is None:
        return None
    if isinstance(fields, dict):
        for field in fields:
            if hasattr(field, "is_terrain") and field.is_terrain:
                return field.name
        return None
    if hasattr(fields, "name"):
        return fields.name
    if isinstance(fields, str):
        return fields
    return None


def _get_type_1_name(user):
    """Extract user's type_1 as a string, handling PokemonType enum."""
    if user is None:
        return None
    type_1 = getattr(user, "type_1", None)
    if type_1 is None:
        return None
    if hasattr(type_1, "name"):
        name = type_1.name
        # Convert "FIRE" → "Fire" for resolve_dynamic_type compatibility
        return name.capitalize()
    return str(type_1)


def _is_user_grounded(user):
    """Check if the user is grounded (not immune to terrain effects)."""
    if user is None:
        return True
    for t in (getattr(user, "type_1", None), getattr(user, "type_2", None)):
        if t is not None:
            tn = t.name if hasattr(t, "name") else str(t)
            if tn.upper() == "FLYING":
                return False
    ability = getattr(user, "ability", None)
    if ability and str(ability).lower() == "levitate":
        return False
    item = getattr(user, "item", None)
    if item and str(item).lower() == "airballoon":
        return False
    return True


# ---------------------------------------------------------------------------
# Field-state label (weather / terrain) for the turn context — EXP-058
# ---------------------------------------------------------------------------
# state_translate otherwise consumes weather/terrain only as a *damage-calc
# input* (see ``_apply_dynamic_calcs_to_move``); the current field state never
# appears as a readable fact in the prompt. So the model cannot connect a
# mon's ability (e.g. Swift Swim) to "it is active right now" — which is the
# root cause of weather-team mis-sequencing (Pelipper rain overwritten by
# Tyranitar sand). These mappings distil ``rules/`` Gen9OU guide §8 (weather)
# / §9 (terrain) into one-line strategic summaries, surfaced via
# ``_format_field_state``. Only strategically-load-bearing facts (type
# modifiers, speed-boost abilities that define weather-sweeper win-cons) are
# kept, to guard against prompt bloat (EXP-002~004 lesson).

# WeatherStatus enum name → (effect summary). See rules/ §8.
_WEATHER_LABEL: Dict[str, str] = {
    "RAINDANCE": "Rain (Water moves ×1.5, Fire ×0.5; Swift Swim / Hydration / Rain Dish abilities active; Thunder never misses)",
    "SUNNYDAY": "Sun (Fire moves ×1.5, Water ×0.5; Chlorophyll / Solar Power / Harvest abilities active; Solar Blade/Beam fire instantly)",
    "SANDSTORM": "Sandstorm (Rock types' Special Defense ×1.5; Sand Rush / Sand Force / Sand Veil abilities active; non-Rock/Ground/Steel lose 1/16 HP per turn)",
    "SNOW": "Snow (Ice types' Defense ×1.5; Blizzard is 100% accurate; Snow Cloak / Ice Body abilities active; no chip damage in Gen 9)",
    "SNOWSCAPE": "Snow (Ice types' Defense ×1.5; Blizzard is 100% accurate; Snow Cloak / Ice Body abilities active; no chip damage in Gen 9)",
    "HAIL": "Hail (non-Ice types lose 1/16 HP per turn; Ice Body / Snow Cloak abilities active)",
    "DESOLATELAND": "Harsh Sun (Water moves fail; Fire moves ×1.5) — Primal weather, only overwritten by other Primal weather",
    "PRIMORDIALSEA": "Heavy Rain (Fire moves fail; Water moves ×1.5) — Primal weather, only overwritten by other Primal weather",
    "DELTASTREAM": "Strong Winds (Flying types' weaknesses become ×1) — Primal weather",
}

# Field enum terrain names (from _normalize_terrain, e.g. ELECTRIC_TERRAIN)
# → (effect summary). See rules/ §9; grounded-only effects are flagged.
_TERRAIN_LABEL: Dict[str, str] = {
    "ELECTRIC_TERRAIN": "Electric Terrain (grounded Pokémon: Electric moves ×1.3, immune to sleep)",
    "GRASSY_TERRAIN": "Grassy Terrain (grounded Pokémon: Grass moves ×1.3, heal 1/16 HP per turn; Earthquake/Bulldoze ×0.5)",
    "PSYCHIC_TERRAIN": "Psychic Terrain (grounded Pokémon: Psychic moves ×1.3, immune to opposing priority moves)",
    "MISTY_TERRAIN": "Misty Terrain (grounded Pokémon: immune to non-volatile status; Dragon moves against them ×0.5)",
}


def _format_field_state(battle) -> str:
    """Build a one-line field-state label (weather + terrain), or "" if neither
    is active.

    Effects are distilled from the rules/ Gen9OU guide §8 (weather) / §9
    (terrain). The "only one weather/terrain; a new setter overwrites it"
    rule is appended once when weather is active — it is the strategic rule
    weather-team sequencing depends on (and the fact the model was missing).
    """
    weather_name = ""
    w = getattr(battle, "weather", None)
    if w is not None and hasattr(w, "name"):
        weather_name = w.name

    terrain_name = _normalize_terrain(getattr(battle, "fields", None))

    parts: List[str] = []
    if weather_name in _WEATHER_LABEL:
        parts.append(f"weather={_WEATHER_LABEL[weather_name]}")
    if terrain_name in _TERRAIN_LABEL:
        parts.append(f"terrain={_TERRAIN_LABEL[terrain_name]}")
    if not parts:
        return ""

    label = "Field: " + "; ".join(parts) + "."
    if weather_name in _WEATHER_LABEL:
        label += " Only one weather/terrain at a time; a new setter overwrites the current one."
    return label


def _apply_dynamic_calcs_to_move(
    move: Move,
    battle: Battle,
    sim: LocalSim,
    user: Pokemon,
    target: Pokemon,
):
    """Apply dynamic move calculations for prompt generation.

    Returns (resolved_type, resolved_base_power, dynamic_info_str).
    All values are None/"" when dynamic flags/calcs are disabled.

    Parameters
    ----------
    move : Move
        The move to resolve.
    battle : Battle
        Current battle state (provides weather, fields, etc.).
    sim : LocalSim
        Simulation object (provides flag settings).
    user : Pokemon
        The pokemon using the move.
    target : Pokemon
        The pokemon targeted by the move.

    Returns
    -------
    (type_str, base_power, info_str)
        type_str: capitalized type name (e.g. "Water") or None.
        base_power: resolved base power (int/float) or None.
        info_str: formatted dynamic info string or "".
    """
    if not (
        getattr(sim, "enable_dynamic_calcs", False)
        and getattr(sim, "enable_dynamic_flags", False)
    ):
        return None, None, ""

    dtype = resolve_dynamic_type(
        move,
        weather=battle.weather,
        user=user,
        terrain=_normalize_terrain(getattr(battle, "fields", None)),
        user_type_1=_get_type_1_name(user),
        user_grounded=_is_user_grounded(user),
        user_item=getattr(user, "item", None),
    )

    dpower = resolve_dynamic_power(
        move,
        weather=battle.weather,
        user=user,
        target=target,
        user_item=getattr(user, "item", None),
        user_status=getattr(user, "status", None),
        target_item=getattr(target, "item", None),
        target_status=getattr(target, "status", None),
    )

    dynamic_info = format_dynamic_info(
        move,
        weather=battle.weather,
        user=user,
        target=target,
        fields=getattr(battle, "fields", None),
        user_item=getattr(user, "item", None),
        user_status=getattr(user, "status", None),
        target_item=getattr(target, "item", None),
        target_status=getattr(target, "status", None),
        terrain=_normalize_terrain(getattr(battle, "fields", None)),
        user_type_1=_get_type_1_name(user),
        user_grounded=_is_user_grounded(user),
    )

    # Normalize type to capitalized form for display
    if dtype:
        dtype = dtype.capitalize()

    # NOTE: oracle dynamic-type/power augmentation now lives in the react
    # battle tools (``battle_tools._resolve_move_outcome_via_oracle``), not in
    # the prompt. Prompt-side oracle injection was an EXP-005/035 noise path
    # (it never reached the sim core / tool layer); ``enable_showdown_oracle``
    # now gates only that single, accurate tool-layer path.

    return dtype, dpower, dynamic_info


def get_turn_summary(sim: LocalSim, battle: Battle, n_turn: int = 5) -> str:
    if "p1" in list(battle.team.keys())[0]:
        context_prompt = f"Historical turns:\n" + "\n".join(
            battle.battle_msg_history.split("[sep]")[-1 * (n_turn + 1) :]
        ).replace("p1a: ", "").replace("p2a:", "opposing").replace(
            "Player1", "You"
        ).replace(
            "Player2", "Opponent"
        )
    else:
        context_prompt = f"Historical turns:\n" + "\n".join(
            battle.battle_msg_history.split("[sep]")[-1 * (n_turn + 1) :]
        ).replace("p2a: ", "").replace("p1a:", "opposing").replace(
            "Player2", "You"
        ).replace(
            "Player1", "Opponent"
        )

    battle_prompt = context_prompt + " Current battle state:\n"
    return battle_prompt


def get_current_status(sim, battle):
    opponent_prompt = ""
    # opponent side conditions
    opponent_side_condition_list = (
        []
    )  # I should add the description for the side condition. and the status.
    for side_condition in battle.opponent_side_conditions:
        opponent_side_condition_list.append(
            " ".join(side_condition.name.lower().split("_"))
        )

    opponent_side_condition = ",".join(opponent_side_condition_list)
    if opponent_side_condition:
        opponent_prompt = (
            opponent_prompt
            + "Opponent team's side condition: "
            + opponent_side_condition
        )

    opponent_prompt += "\n"

    active_pokemon_prompt = ""

    side_condition_list = []
    for side_condition in battle.side_conditions:

        side_condition_name = " ".join(side_condition.name.lower().split("_"))
        if side_condition == SideCondition.SPIKES:
            effect = " (cause damage to your pokémon when switch in except flying type)"
        elif side_condition == SideCondition.STEALTH_ROCK:
            effect = " (cause rock-type damage to your pokémon when switch in)"
        elif side_condition == SideCondition.STICKY_WEB:
            effect = " (reduce the speed stat of your pokémon when switch in)"
        elif side_condition == SideCondition.TOXIC_SPIKES:
            effect = " (cause your pokémon toxic when switch in)"
        else:
            effect = ""

        side_condition_name = side_condition_name + effect
        side_condition_list.append(side_condition_name)

    side_condition_prompt = ",".join(side_condition_list)

    if side_condition_prompt:
        active_pokemon_prompt = (
            active_pokemon_prompt
            + "Your team's side condition: "
            + side_condition_prompt
            + "\n"
        )

    # The active pokemon
    active_hp_fraction = round(
        battle.active_pokemon.current_hp / battle.active_pokemon.max_hp * 100
    )
    active_type = ""
    if battle.active_pokemon.type_1:
        active_type += battle.active_pokemon.type_1.name.capitalize()
        if battle.active_pokemon.type_2:
            active_type = (
                active_type + " and " + battle.active_pokemon.type_2.name.capitalize()
            )

    try:
        active_ability = sim.ability_effect[battle.active_pokemon.ability]["name"]
        ability_effect = sim.ability_effect[battle.active_pokemon.ability]["effect"]
    except:
        active_ability = battle.active_pokemon.ability
        ability_effect = ""

    # item
    if battle.active_pokemon.item:
        try:
            active_item = sim.item_effect[battle.active_pokemon.item]["name"]
            item_effect = sim.item_effect[battle.active_pokemon.item]["effect"]
            active_item = f"{active_item}({item_effect})"
        except:
            active_item = battle.active_pokemon.item
    else:
        active_item = ""

    active_pokemon_prompt = (
        f"Your current pokemon:{battle.active_pokemon.species},Type:{active_type},HP:{active_hp_fraction}%"
        + (
            f"Status:{sim.check_status(battle.active_pokemon.status)},"
            if sim.check_status(battle.active_pokemon.status)
            else ""
        )
        + (
            f"Ability:{active_ability}({ability_effect}),"
            if ability_effect
            else f"Ability:{active_ability},"
        )
        + (f"Item:{active_item}" if active_item else "")
    )

    return opponent_prompt + active_pokemon_prompt


def get_status_mon(mon: Pokemon, sim: LocalSim):
    active_hp_fraction = round(mon.current_hp / mon.max_hp * 100)
    active_type = ""
    if mon.type_1:
        active_type += mon.type_1.name.capitalize()
        if mon.type_2:
            active_type = active_type + " and " + mon.type_2.name.capitalize()

    try:
        active_ability = sim.ability_effect[mon.ability]["name"]
        ability_effect = sim.ability_effect[mon.ability]["effect"]
    except:
        active_ability = mon.ability
        ability_effect = ""

    # item
    if mon.item:
        try:
            active_item = sim.item_effect[mon.item]["name"]
            item_effect = sim.item_effect[mon.item]["effect"]
            active_item = f"{active_item}({item_effect})"
        except:
            active_item = mon.item
    else:
        active_item = ""

    pokemon_prompt = (
        f"Pokemon:{mon.species},Type:{active_type},HP:{active_hp_fraction}%"
        + (
            f"Status:{sim.check_status(mon.status)},"
            if sim.check_status(mon.status)
            else ""
        )
        + (
            f"Ability:{active_ability}({ability_effect}),"
            if ability_effect
            else f"Ability:{active_ability},"
        )
        + (f"Item:{active_item}" if active_item else "")
        + (f"Tera type:{mon._terastallized_type} Is terastallized? {mon.terastallized}")
    )
    return pokemon_prompt + "\n"


def get_macro_strat(sim: LocalSim, battle: Battle) -> str:
    """
    This should be the system prompt.
    """
    # with open('poke_env/data/static/teams/gen9ou1_strat.txt', 'r') as f:
    #     text = f.read()
    return sim.strategy
    return ""


def get_number_turns_faint(
    mon: Pokemon,
    move: Move,
    mon_opp: Pokemon,
    sim: LocalSim,
    boosts1: Dict[str, int] = None,
    boosts2: Dict[str, int] = None,
    return_hp=False,
) -> int:
    # @TODO: power up punch stat boost
    _, hp_remaining, _, _, turns = sim.calculate_remaining_hp(
        mon,
        mon_opp,
        move,
        None,
        boosts1=boosts1,
        boosts2=boosts2,
        return_turns=True,
        team=sim.battle.team,
        opp_team=sim.battle.opponent_team,
    )
    turns = int(np.ceil(turns))
    # print(mon.species, mon_opp.species, move.id, hp_remaining, turns)
    # input()
    if return_hp:
        return turns, hp_remaining
    return turns


def get_status_num_turns_fnt(
    mon: Pokemon,
    move: Move,
    mon_opp: Pokemon,
    sim: LocalSim,
    boosts: Dict[str, int] = None,
) -> int:
    def boost(stat: str, amount: float):
        boosts[stat] += amount
        boosts[stat] = np.floor(boosts[stat])
        if boosts[stat] > 6:
            boosts[stat] = 6
        elif boosts[stat] < -6:
            boosts[stat] = -6
        return

    turns = []
    multiple_stat_raises = True
    if move.id == "swordsdance":
        if boosts["atk"] == 6:
            return np.inf
        boost("atk", 2.0)
    elif move.id == "curse" and "ghost" not in mon.types:
        if boosts["atk"] == 6:
            return np.inf
        boost("atk", 1.5)
        boost("def", 1.5)
        boost("spe", 0.5)
    elif move.id == "noretreat":
        boost("hp", 1.5)
        boost("atk", 1.5)
        boost("def", 1.5)
        boost("spa", 1.5)
        boost("spd", 1.5)
        boost("spe", 1.5)
        multiple_stat_raises = False
    elif move.id == "bellydrum":
        # @TODO: cut own hp in half
        boost("atk", 6.0)
        multiple_stat_raises = False
    elif move.id == "filletaway":
        # @TODO: cut own hp in half
        boost("atk", 2.0)
        boost("spa", 2.0)
        boost("spe", 2.0)
        multiple_stat_raises = False
    elif move.id == "nastyplot":
        if boosts["spa"] == 6:
            return np.inf
        boost("spa", 2.0)
    elif move.id == "tailflow":
        if boosts["spa"] == 6:
            return np.inf
        boost("spa", 2.5)
    elif move.id == "calmmind":
        if boosts["spa"] == 6:
            return np.inf
        boost("spa", 1.5)
        boost("spd", 1.5)
    elif move.id == "dragondance":
        if boosts["atk"] == 6:
            return np.inf
        boost("atk", 1.5)
        boost("spe", 1.5)
    elif move.id == "shellsmash":
        if boosts["atk"] == 6 and boosts["spa"] == 6:
            return np.inf
        boost("atk", 2.0)
        boost("spa", 2.0)
        boost("def", 0.5)
        boost("spd", 0.5)
    elif move.id == "quiverdance":
        if boosts["spa"] == 6:
            return np.inf
        boost("spa", 1.5)
        boost("spd", 1.5)
        boost("spe", 1.5)
    elif move.id == "geomancy":
        if boosts["spa"] == 6:
            return np.inf
        boost("spa", 2.0)
        boost("spd", 2.0)
        boost("spe", 2.0)
    elif move.id == "bulkup":
        if boosts["atk"] == 6:
            return np.inf
        boost("atk", 1.5)
    else:
        return np.inf
    if multiple_stat_raises:
        t_new = 1 + get_status_num_turns_fnt(
            mon, move, mon_opp, sim, boosts=boosts.copy()
        )
        turns.append(t_new)

    for move_id in mon.moves:
        if move_id == move.id:
            continue
        if mon.moves[move_id].category == MoveCategory.STATUS:
            continue
        t_new = 1 + get_number_turns_faint(
            mon, mon.moves[move_id], mon_opp, sim, boosts1=boosts.copy()
        )
        turns.append(t_new)
    if len(turns) > 0:
        return np.min(turns)
    return np.inf


def get_move_prompt(
    mon: Pokemon,
    mon_opp: Pokemon,
    sim: LocalSim,
    is_player: bool = False,
):
    move_prompt = ""
    moves = sim.get_opponent_current_moves(mon=mon, is_player=is_player)

    def call_dmg_calc(mon: Pokemon, mon_opp: Pokemon, move: Move):
        move_prompt = ""
        t = 0
        if move.category == MoveCategory.STATUS:
            # apply stat boosting effects to see if it will KO in fewer turns
            t = get_status_num_turns_fnt(
                mon, move, mon_opp, sim, boosts=mon._boosts.copy()
            )
            move_prompt += f"{move_id}: {sim.move_effect[move.id]} {t} turns to KO opponent's pokemon\n"
            # move_prompt += f'{move_id}: {sim.move_effect[move.id]}\n'
        else:
            t = get_number_turns_faint(
                mon,
                move,
                mon_opp,
                sim,
                boosts1=mon._boosts.copy(),
                boosts2=mon_opp.boosts.copy(),
            )
            move_prompt += f"{move_id}: {t} turns to KO opponent's pokemon\n"

        return move_prompt, t

    for move_id in moves:
        # @TODO: fix nothing coming up
        if "nothing" == move_id:
            continue
        # move = mon.moves[move_id]
        move = Move(move_id, gen=sim.gen.gen)
        if mon.is_dynamaxed:
            move = move.dynamaxed
            # check if the move is status move -> change to max guard
            if move.category == MoveCategory.STATUS:
                move_prompt += f"{move_id}: inf turn to KO opponent's pokemon. This will fully protect your pokemon from all damage."
                continue

        prompt_new, _ = call_dmg_calc(mon, mon_opp, move)
        move_prompt += prompt_new

        # if move.category == MoveCategory.STATUS:
        #    # apply stat boosting effects to see if it will KO in fewer turns
        #    t = get_status_num_turns_fnt(mon, move, mon_opp, sim, boosts=mon._boosts.copy())
        #    move_prompt += f'{move_id}: {sim.move_effect[move.id]} {t} turns to KO opponent\'s pokemon\n'
        #    # move_prompt += f'{move_id}: {sim.move_effect[move.id]}\n'
        # else:
        #    t = get_number_turns_faint(mon, move, mon_opp, sim, boosts1=mon._boosts.copy(), boosts2=mon_opp.boosts.copy())
        #    move_prompt += f'{move_id}: {t} turns to KO opponent\'s pokemon\n'

    if sim.battle._data.gen == 8 and sim.battle.can_dynamax:
        # give data about if bot were to dynamax
        move_prompt += f"If {mon.species} uses 'dynamax':\n"
        for move_id in moves:
            if "nothing" == move_id:
                continue
            move = Move(move_id, gen=sim.gen.gen).dynamaxed
            prompt_new, _ = call_dmg_calc(mon, mon_opp, move)
            move_prompt += prompt_new

    if sim.battle._data.gen == 9 and sim.battle.can_tera:

        if not mon_opp.terastallized:

            # untera'd mon vs tera'd opp
            move_prompt += f"{mon.species}'s moves if opponent's {mon_opp.species} uses 'terastallize':\n"
            mon_opp.terastallize()
            for move_id in moves:
                if "nothing" == move_id:
                    continue
                move = Move(move_id, gen=sim.gen.gen)
                prompt_new, _ = call_dmg_calc(mon, mon_opp, move)
                move_prompt += prompt_new

            # tera'd mon vs tera'd opp
            move_prompt += f"{mon.species}'s moves if it uses 'terastallize' and opponent's {mon_opp.species} uses 'terastallize':\n"
            mon.terastallize()
            for move_id in moves:
                if "nothing" == move_id:
                    continue
                move = Move(move_id, gen=sim.gen.gen)
                prompt_new, _ = call_dmg_calc(mon, mon_opp, move)
                move_prompt += prompt_new

            # tera'd mon vs untera'd opp
            move_prompt += f"{mon.species}'s moves if it uses 'terastallize' and opponent's {mon_opp.species} does NOT use 'terastallize':\n"
            mon_opp.unterastallize()
            for move_id in moves:
                if "nothing" == move_id:
                    continue
                move = Move(move_id, gen=sim.gen.gen)
                prompt_new, _ = call_dmg_calc(mon, mon_opp, move)
                move_prompt += prompt_new

            mon.unterastallize()

        else:
            # tera'd mon vs opp (tera'd or untera'd)
            move_prompt += f"{mon.species}'s moves if it uses 'terastallize'"
            mon.terastallize()
            for move_id in moves:
                if "nothing" == move_id:
                    continue
                move = Move(move_id, gen=sim.gen.gen)
                prompt_new, _ = call_dmg_calc(mon, mon_opp, move)
                move_prompt += prompt_new
            mon.unterastallize()

    return move_prompt


def get_move_opp_prompt(
    mon: Pokemon,
    mon_opp: Pokemon,
    sim: LocalSim,
):
    move_prompt = ""
    moves = sim.get_opponent_current_moves()

    def call_dmg_calc(mon: Pokemon, mon_opp: Pokemon, move: Move):
        move_prompt = ""

        if move.category == MoveCategory.STATUS:
            # apply stat boosting effects to see if it will KO in fewer turns
            t = 1 + get_status_num_turns_fnt(
                mon, move, mon_opp, sim, boosts=mon._boosts.copy()
            )
            move_prompt += (
                f"{move_id}: {sim.move_effect[move.id]} {t} turns to KO your pokemon\n"
            )
            # move_prompt += f'{move_id}: {sim.move_effect[move.id]}\n'
        else:
            t = 1 + get_number_turns_faint(
                mon,
                move,
                mon_opp,
                sim,
                boosts1=mon._boosts.copy(),
                boosts2=mon_opp.boosts.copy(),
            )
            move_prompt += f"{move_id}: {t} turns to KO your pokemon\n"

        return move_prompt

    for move_id in moves:
        # @TODO: fix nothing coming up
        if "nothing" == move_id:
            continue
        move = Move(move_id, gen=sim.gen.gen)
        if mon.is_dynamaxed:
            move = move.dynamaxed
            # check if the move is status move -> change to max guard
            if move.category == MoveCategory.STATUS:
                move_prompt += f"{move_id}: inf turn to KO your pokemon. This will fully protect opponent's pokemon from all damage."
                continue

        move_prompt += call_dmg_calc(mon_opp, mon, move)

        # if move.category == MoveCategory.STATUS:
        #     # apply stat boosting effects to see if it will KO in fewer turns
        #     t = 1+get_status_num_turns_fnt(mon_opp, move, mon, sim, boosts=mon_opp._boosts.copy())
        #     move_prompt += f'{move_id}: {sim.move_effect[move.id]} {t} turns to KO your pokemon\n'
        #     # move_prompt += f'{move_id}: {sim.move_effect[move.id]}\n'
        # else:
        #     t = 1+get_number_turns_faint(mon_opp, move, mon, sim, boosts1=mon_opp._boosts.copy(), boosts2=mon.boosts.copy())
        #     move_prompt += f'{move_id}: {t} turns to KO your pokemon\n'

    # give additional information of what happens if bot dynamaxes
    if (
        sim.battle._data.gen == 8
        and sim.battle.opponent_can_dynamax
        and mon_opp.active
        and mon.active
    ):  # only show relevant info
        move_prompt += f"If opponent's {mon_opp.species} uses 'dynamax':\n"
        for move_id in moves:
            if "nothing" == move_id:
                continue
            move = Move(move_id, gen=sim.gen.gen).dynamaxed

            move_prompt += call_dmg_calc(mon_opp, mon, move)

            # if move.category == MoveCategory.STATUS:
            #     # apply stat boosting effects to see if it will KO in fewer turns
            #     t = 1+get_status_num_turns_fnt(mon_opp, move, mon, sim, boosts=mon_opp._boosts.copy())
            #     move_prompt += f'{move_id}: {sim.move_effect[move.id]} {t} turns to KO your pokemon\n'
            #     # move_prompt += f'{move_id}: {sim.move_effect[move.id]}\n'
            # else:
            #     t = 1+get_number_turns_faint(mon_opp, move, mon, sim, boosts1=mon_opp._boosts.copy(), boosts2=mon.boosts.copy())
            #     move_prompt += f'{move_id}: {t} turns to KO your pokemon\n'

    if (
        sim.battle._data.gen == 9
        and sim.battle.opponent_can_tera
        and mon_opp.active
        and mon.active
    ):
        if not mon.terastallized:
            # untera'd opp vs tera'd mon
            move_prompt += f"opponent's {mon_opp.species} moves if {mon.species} uses 'terastallize':\n"
            mon.terastallize()
            for move_id in moves:
                if "nothing" == move_id:
                    continue
                move = Move(move_id, gen=sim.gen.gen)
                move_prompt += call_dmg_calc(mon_opp, mon, move)

            # tera'd opp vs tera'd mon
            move_prompt += f"opponent's{mon_opp.species} moves if it uses 'terastallize' and {mon.species} uses 'terastallize':\n"
            mon_opp.terastallize()
            for move_id in moves:
                if "nothing" == move_id:
                    continue
                move = Move(move_id, gen=sim.gen.gen)
                move_prompt += call_dmg_calc(mon_opp, mon, move)

            # tera'd opp vs untera'd mon
            move_prompt += f"opponent's {mon_opp.species} moves if it uses 'terastallize' and {mon.species} does NOT use 'terastallize':\n"
            mon.unterastallize()
            for move_id in moves:
                if "nothing" == move_id:
                    continue
                move = Move(move_id, gen=sim.gen.gen)
                move_prompt += call_dmg_calc(mon_opp, mon, move)
            mon_opp.unterastallize()

        else:
            # tera'd opp vs mon (tera'd or untera'd)
            move_prompt += (
                f"opponent's {mon_opp.species} moves if it uses 'terastallize'"
            )
            mon_opp.terastallize()
            for move_id in moves:
                if "nothing" == move_id:
                    continue
                move = Move(move_id, gen=sim.gen.gen)
                move_prompt += call_dmg_calc(mon_opp, mon, move)
            mon_opp.unterastallize()

    return move_prompt


def get_speed_prompt(mon: Pokemon, mon_opp: Pokemon, sim: LocalSim):
    mon_stats = mon.calculate_stats(battle_format=sim.format)
    mon_opp_stats = mon_opp.calculate_stats(battle_format=sim.format)
    if mon_stats["spe"] > mon_opp_stats["spe"]:
        return f"{mon.species} outspeeds {mon_opp.species}\n"
    else:
        return f"{mon_opp.species} outspeeds {mon.species}\n"


def estimate_matchup(
    sim: LocalSim, battle: Battle, mon: Pokemon, mon_opp: Pokemon, is_opp: bool = False
):
    hp_remaining = []
    hps = []
    moves = list(mon.moves.keys())
    if len(moves) == 0:
        moves = sim.get_opponent_current_moves(mon=mon)
    if battle.active_pokemon.species == mon.species and not is_opp:
        moves = [move.id for move in battle.available_moves]
    for move_id in moves:
        move = Move(move_id, gen=sim.gen.gen)
        t = np.inf
        if move.category == MoveCategory.STATUS:
            # apply stat boosting effects to see if it will KO in fewer turns
            t, hp = get_status_num_turns_fnt(
                mon,
                move,
                mon_opp,
                sim,
                boosts=mon._boosts.copy(),
            )
        else:
            t, hp = get_number_turns_faint(
                mon,
                move,
                mon_opp,
                sim,
                boosts1=mon._boosts.copy(),
                boosts2=mon_opp.boosts.copy(),
            )
        hp_remaining.append(t)
        hps.append(hp)
        # _, hp2, _, _ = sim.calculate_remaining_hp(battle.active_pokemon, battle.opponent_active_pokemon, move, None)
        # hp_remaining.append(hp2)
    hp_best_index = np.argmin(hp_remaining)
    best_move = moves[hp_best_index]
    best_move_turns = hp_remaining[hp_best_index]
    return Move(best_move, gen=sim.gen.gen), best_move_turns, hps


def get_micro_strat(sim: LocalSim, battle: Battle) -> str:
    """
    Create matchup information about moves, speed
    """
    micro_prompt = ""
    for mon in battle.team.values():
        micro_prompt += get_status_mon(mon, sim)
    for mon_opp in battle.opponent_team.values():
        micro_prompt += get_status_mon(mon_opp, sim)
    for mon in battle.team.values():
        if mon.fainted:
            continue
        for mon_opp in battle.opponent_team.values():
            if mon_opp.fainted:
                continue
            if battle.active_pokemon.species == mon.species:
                micro_prompt += "Current pokemon:\n"
                micro_prompt += f"{mon.species} vs. {mon_opp.species}:\n"
                micro_prompt += get_speed_prompt(mon, mon_opp, sim)
                micro_prompt += f"{mon.species}'s moves:\n"
                micro_prompt += get_move_prompt(mon, mon_opp, sim, is_player=True)
                # opponent moves
                micro_prompt += f"Opponent moves: {mon_opp.species}\n"
                micro_prompt += get_move_opp_prompt(mon, mon_opp, sim)
                micro_prompt += "\n"
            else:
                micro_prompt += "Requires switch:\n"
                micro_prompt += f"{mon.species} vs. {mon_opp.species}:\n"
                micro_prompt += get_speed_prompt(mon, mon_opp, sim)
                micro_prompt += f"{mon.species}'s moves:\n"
                micro_prompt += get_move_prompt(mon, mon_opp, sim)
                # opponent moves
                micro_prompt += f"Opponent moves: {mon_opp.species}\n"
                micro_prompt += get_move_opp_prompt(mon, mon_opp, sim)
                micro_prompt += "\n"
            # else:
            #     mon_opp_stats = mon_opp.calculate_stats(battle_format=sim.format)
            #     mon_stats = mon.calculate_stats(battle_format=sim.format)
            #     # estimate player side matchup
            #     _, best_move_turns = estimate_matchup(sim, battle, mon, mon_opp)
            #     best_move_turns = best_move_turns + 1   # switch
            #     # estimate opponent side matchup
            #     _, opp_move_turns = estimate_matchup(sim, battle, mon_opp, mon, is_opp=True)
            #     # ignore scenario where opponent wins
            #     macro_prompt = f'{best_move_turns} turns to KO opponent. '
            #     if opp_move_turns > best_move_turns or (opp_move_turns == best_move_turns and mon_stats['spe'] <= mon_opp_stats['spe']):
            #         macro_prompt = 'Opponent wins matchup'
            #     micro_prompt += 'Requires switch:\n'
            #     micro_prompt += f'{mon.species} vs. {mon_opp.species}:\n'
            #     micro_prompt += get_speed_prompt(mon, mon_opp, sim)
            #     micro_prompt += f'{mon.species}\'s moves:\n'
            #     micro_prompt += macro_prompt
            #     # opponent moves
            #     micro_prompt += f'Opponent moves: {mon_opp.species}\n'
            #     micro_prompt += get_move_opp_prompt(mon, mon_opp, sim)
            #     micro_prompt += '\n'

    return micro_prompt


_STATUS_STRATEGIC_LABEL: Dict[str, str] = {
    # --- Setup counters: force out / lock / remove boosts ---
    "roar": "PHAZE — forces opponent to switch (breaks a setup sweeper)",
    "whirlwind": "PHAZE — forces opponent to switch (breaks a setup sweeper)",
    "circlethrow": "PHAZE — forces opponent to switch (breaks a setup sweeper)",
    "dragontail": "PHAZE — forces opponent to switch (breaks a setup sweeper)",
    "haze": "HAZE — removes ALL stat boosts both sides (hard counter to setup)",
    "clearsmog": "CLEAR SMOG — removes opponent's stat boosts (counters setup)",
    "encore": "ENCORE — locks opponent into their last move 3 turns (punishes setup)",
    "taunt": "TAUNT — opponent cannot use status moves 3 turns (blocks setup/recovery)",
    # --- Status infliction ---
    "willowisp": "BURN — halves opponent's physical damage (counters physical sweepers)",
    "scorchingsands": "BURN chance — may halve opponent's physical damage",
    "toxic": "BAD POISON — escalating chip damage each turn (stall vs walls/tanks)",
    "toxicspikes": "POISON SPIKES — poisons incoming grounded foes (chip)",
    "thunderwave": "PARALYSIS — halves foe speed + ~25% skip chance (speed control)",
    "nuzzle": "PARALYSIS — paralyzes foe + tiny damage (speed control)",
    "stunspore": "PARALYSIS — paralyzes foe (speed control)",
    "glare": "PARALYSIS — paralyzes foe (speed control)",
    "spore": "SLEEP — foe skips turns (100% acc; strong disruption)",
    "sleeppowder": "SLEEP — foe skips turns (disruption)",
    "hypnosis": "SLEEP — foe skips turns (disruption)",
    "yawn": "SLEEP — foe falls asleep next turn (forces a switch)",
    # --- Self setup (win-condition enabler) ---
    "swordsdance": "SETUP — +2 Attack (sweep setup)",
    "dragondance": "SETUP — +1 Atk/+1 Spe (sweep setup)",
    "calmmind": "SETUP — +1 SpA/+1 SpD (special sweep/tank setup)",
    "nastyplot": "SETUP — +2 SpA (special sweep setup)",
    "bulkup": "SETUP — +1 Atk/+1 Def (physical sweep/tank setup)",
    "quiverdance": "SETUP — +1 SpA/+1 SpD/+1 Spe (special sweep setup)",
    "shellsmash": "SETUP — +2 Atk/SpA/Spe, −1 Def/SpD (high-risk sweep setup)",
    "growth": "SETUP — +Atk/SpA (+2 in sun)",
    "stockpile": "SETUP — +Def/+SpD (tank setup)",
    "irondefense": "SETUP — +2 Def (wall setup)",
    "amnesia": "SETUP — +2 SpD (special wall setup)",
    "storedpower": "ATTACK — power scales with YOUR stat boosts (sweep finisher)",
    # --- Entry hazards / hazard control ---
    "stealthrock": "HAZARD — sets Stealth Rock (chip on every switch-in)",
    "spikes": "HAZARD — sets Spikes (chip on grounded switch-ins)",
    "stickyweb": "HAZARD — sets Sticky Web (lowers foe Speed on switch-in)",
    "rapidspin": "HAZARD CLEAR — removes entry hazards + +1 Spe",
    "defog": "HAZARD CLEAR — removes hazards both sides",
    # --- Recovery / sustain ---
    "recover": "RECOVER — restores 50% HP (sustain)",
    "softboiled": "RECOVER — restores 50% HP (sustain)",
    "slackoff": "RECOVER — restores 50% HP (sustain)",
    "roost": "RECOVER — restores 50% HP (sustain; briefly drops Flying typing)",
    "rest": "RECOVER — full HP + cures status, sleeps 2 turns",
    "wish": "RECOVER — heals self or next switch-in next turn",
    "healpulse": "RECOVER — heals target (doubles support)",
    "healingwish": "SACRIFICE — faints self, full-heals next switch-in",
    "milkdrink": "RECOVER — restores 50% HP (sustain)",
    # --- Drain / leech (chip + sustain) ---
    "drainingkiss": "DRAIN — damages and heals ~75% of damage dealt",
    "gigadrain": "DRAIN — damages and heals ~50% of damage dealt",
    "hornleech": "DRAIN — damages and heals ~50% of damage dealt",
    "leechseed": "LEECH — drains foe HP each turn (stall)",
    # --- Pivot (preserve momentum / scouting) ---
    "uturn": "PIVOT — attacks then switches (preserves momentum)",
    "voltswitch": "PIVOT — attacks then switches (preserves momentum)",
    "flipturn": "PIVOT — attacks then switches (preserves momentum)",
    "partingsot": "PIVOT — lowers foe Atk then switches",
    "chillyreception": "PIVOT — sets Snow then switches",
    "shedtail": "PIVOT — creates Substitute then switches",
    "teleport": "PIVOT — slow switch (brings in a teammate safely)",
    # --- Disruption / item / protect ---
    "knockoff": "ITEM REMOVAL — removes foe's item (−damage/utility)",
    "trick": "ITEM SWAP — trades items (can cripple a choiced/setup foe)",
    "substitute": "DECOY — blocks status/one hit (stall/scout)",
    "protect": "PROTECT — blocks all hits one turn (scout/stall/Stall damage)",
    "detect": "PROTECT — blocks all hits one turn (scout/stall)",
    "kingsshield": "PROTECT — blocks hits, lowers foe Atk on contact",
    "burningbulwark": "PROTECT — blocks hits + burns contact attackers",
    "banefulbunker": "PROTECT — blocks hits + poisons contact attackers",
    "spikyshield": "PROTECT — blocks hits + damages contact attackers",
    # --- Stat-lowering on opponent ---
    "mysticalfire": "STAT DROP — lowers foe SpA (softens special threat)",
    "snarl": "STAT DROP — lowers foe SpA",
    "featherdance": "STAT DROP — −2 foe Atk",
    "growl": "STAT DROP — −1 foe Atk",
    "intimidate": "ABILITY — −1 foe Atk on entry",
    "faketears": "STAT DROP — −2 foe SpD",
    "leer": "STAT DROP — −1 foe Def",
    # --- Other utility ---
    "tidyup": "SETUP+CLEAR — +1 Atk/Spe, removes hazards",
    "courtchange": "UTILITY — swaps hazards/screens between sides",
    "destinybond": "REVENGE — if user faints next turn, foe also faints",
    "perishsong": "STALL — both active faint in 3 turns (forces switches)",
    "trickroom": "FIELD — reverses turn order for 5 turns (slow team enabler)",
}


def _labeled_move_choices(battle) -> list:
    out = []
    for move in battle.available_moves:
        mid = str(move.id).lower().replace(" ", "")
        label = _STATUS_STRATEGIC_LABEL.get(mid)
        out.append(f"{move.id} [{label}]" if label else move.id)
    return out


def get_avail_actions(sim: LocalSim, battle: Battle) -> str:
    move_choices = _labeled_move_choices(battle)

    # add gimmick action to available actions
    # if battle._data.gen == 8:
    #     if battle.can_dynamax and not battle._dynamax_intent:
    #         move_choices.append('dynamax')

    # if battle._data.gen == 9:
    #     if battle.can_tera and not battle._tera_intent:
    #         move_choices.append('terastallize')

    action_prompt_move = f" Your current Pokemon: {battle.active_pokemon.species}.\nChoose only from the following action choices:\n"
    if len(move_choices) > 0:
        action_prompt_move += f"[<move_name>] = {move_choices}\n"

    # Switch
    action_prompt_switch = f"You have {len(battle.available_switches)} pokemons:\n"
    switch_choices = []
    for mon in battle.available_switches:
        if mon.species not in switch_choices:
            switch_choices.append(mon.species)
    # switch_choices = [pokemon.species for pokemon in battle.available_switches]
    if len(switch_choices) > 0:
        action_prompt_switch += f"[<switch_pokemon_name>] = {switch_choices}\n"

    return action_prompt_move, action_prompt_switch


def get_gimmick_prompt(sim: LocalSim, battle: Battle):
    gen = battle._data.gen

    gimmick_prompt = ""

    if gen == 8:
        if battle.can_dynamax or battle.opponent_can_dynamax:
            # gimmick_prompt = '\'dynamax\' temporarily increases a Pokemon\'s max hit points as well as the damage dealt by its moves for 3 turns. You can only \'dynamax\' one Pokemon per battle. You can choose to \'dynamax\' and use another move in this same turn.'
            # gimmick_prompt += 'If you choose to \'dyanamax\' this turn, please structure your response as [<move_name>, \'dynamax\'], where <move_name> is your intended move.\n'
            gimmick_prompt = "'dynamax' temporarily increases a Pokemon's max hit points as well as the damage dealt by its moves for 3 turns. You can only 'dynamax' one Pokemon per battle. You can choose to 'dynamax' and use another move in the same turn.\n"
            # gimmick_prompt += 'If you choose to \'dyanamax\' this turn, please structure your response as [<move_name>, \'dynamax\'], where <move_name> is your intended move.\n'

    elif gen == 9:
        if battle.can_tera or battle.opponent_can_tera:
            # gimmick_prompt = '\'terastallize\' changes a Pokemon\'s defensive typing to solely their tera type, meaning their resistances and weaknesses can change. It also gives them a boost to moves of their new typing. You can only \'terastallize\' one Pokemon per battle, and it will last on that Pokemon until they are KO\'d or the battle ends. You can choose to \'terastallize\' and use another move in this same turn.'
            # gimmick_prompt += 'If you choose to \'terastallize\' this turn, please structure your response as [<move_name>, \'terastallize\'], where <move_name> is your intended move.\n'
            gimmick_prompt = "'terastallize' changes a Pokemon's defensive typing to solely their tera type, meaning their resistances and weaknesses can change. It also gives them a boost to moves of their new typing. You can only 'terastallize' one Pokemon per battle, and it will last on that Pokemon until they are KO'd or the battle ends. You can choose to 'terastallize' and use another move in the same turn.\n"
            # gimmick_prompt += 'If you choose to \'terastallize\' this turn, please structure your response as [<move_name>, \'terastallize\'], where <move_name> is your intended move.\n'

    return gimmick_prompt


def get_gimmick_motivation(sim: LocalSim, battle: Battle):
    gen = battle._data.gen

    gimmick_motiviation_prompt = ""

    if gen == 8:
        # if battle._dynamax_intent and not battle.active_pokemon.is_dynamaxed:
        #     gimmick_motiviation_prompt += 'You are about to \'dynamax\' this turn, you should choose a move with this in mind.\n'

        if battle.can_dynamax:
            gimmick_motiviation_prompt += (
                "You are able to use ['dynamax'] this turn as well.\n"
            )

        if sim._should_dynamax(battle):
            # gimmick_motiviation_prompt += "You are able to use [\'dynamax\'] this turn as well. It is recommended you choose \'dynamax\' this turn as your move over the other moves listed.\n"
            gimmick_motiviation_prompt += "It is recommended you choose to 'dynamax' this turn paired with a move from your available moves.\n"

        elif battle.active_pokemon.is_dynamaxed:
            if battle.dynamax_turns_left == 0:
                gimmick_motiviation_prompt += f"You are currently 'dynamaxed' for {battle.dynamax_turns_left} more turns.\n"
            else:
                gimmick_motiviation_prompt += (
                    f"This is your last turn while 'dynamaxed'.\n"
                )

            if battle.dynamax_turns_left > 0:
                gimmick_motiviation_prompt += "Switching now will end the 'dynamax' condition early. It is generally not recommended to switch to another Pokemon while you are currently 'dynamaxed'. You will not be able to 'dynamax' later.\n"

        if battle.opponent_active_pokemon.is_dynamaxed:
            gimmick_motiviation_prompt += f"Opponent is 'dynamaxed' for {sim.battle.opponent_dynamax_turns_left} more turns.\n"

    elif gen == 9:
        # if battle._tera_intent and not battle.active_pokemon.terastallized:
        #     gimmick_motiviation_prompt += 'You are about to \'terastallize\', you should choose your next move with the knowledge that you will be a different type.\n'

        if battle.can_tera:
            gimmick_motiviation_prompt += (
                "You are able to use ['terastallize'] this turn as well.\n"
            )

        if sim._should_terastallize(battle):
            # gimmick_motiviation_prompt += "You are able to use [\'terastallize\'] this turn as well. It is recommended you choose \'terastallize\' this turn as your move over the other moves listed.\n"
            gimmick_motiviation_prompt += "It is recommended you choose to 'terastallize' this turn paired with a move from your available moves.\n"

    return gimmick_motiviation_prompt


def prompt_translate(sim: LocalSim, battle: Battle, return_actions=False) -> str:
    battle_prompt = get_turn_summary(sim, battle, n_turn=16)
    macro_prompt = get_macro_strat(sim, battle)
    # print(f'macro prompt:\n{macro_prompt}')
    micro_prompt = get_micro_strat(sim, battle)
    # print(f'micro prompt:\n{micro_prompt}')
    action_prompt_move, action_prompt_switch = get_avail_actions(sim, battle)

    state_prompt = get_current_status(sim, battle)

    gimmick_prompt = get_gimmick_prompt(sim, battle)

    gimmick_motivation_prompt = get_gimmick_motivation(sim, battle)
    # action_prompt_list = get_avail_actions_list(sim, battle)
    # print(f'avail actions prompt:\n{action_prompt_move}\n{action_prompt_switch}')
    # action_prompt = "Choose the best action to KO the opponent's pokemon in the least turns.\n"
    action_prompt = f"Recall the information about each of {battle.active_pokemon.species}'s move actions and available switch actions. Which move or switch will KO the opponent's pokemon in the fewest turns in order to win against the opponent?\n"

    if battle.active_pokemon.fainted:  # passive switching

        system_prompt = (
            f"You are a pokemon battler in generation {sim.gen.gen} OU format Pokemon Showdown that targets to win the pokemon battle. Your {battle.active_pokemon.species} just fainted. Choose a suitable pokemon to continue the battle. Here are some tips:"
            " Compare the speeds of your pokemon to the opposing pokemon, which determines who take the move first."
            " Consider the defense state and type-resistance of your pokemon when its speed is lower than the opposing pokemon."
            " Consider the move-type advantage of your pokemon pokemon when its speed is higher than the opposing pokemon."
        )

        system_prompt = system_prompt + macro_prompt
        state_prompt = battle_prompt + micro_prompt + gimmick_prompt
        state_action_prompt = (
            action_prompt + gimmick_motivation_prompt + action_prompt_switch
        )

    else:  # take a move or active switch

        system_prompt = (
            f"You are a pokemon battler in generation {sim.gen.gen} OU format Pokemon Showdown that targets to win the pokemon battle. You can choose to take a move or switch in another pokemon. Here are some battle tips:"
            " Use status-boosting moves like swordsdance, calmmind, dragondance, nastyplot strategically. The boosting will be reset when pokemon switch out."
            " Set traps like stickyweb, spikes, toxicspikes, stealthrock strategically."
            " When face to a opponent is boosting or has already boosted its attack/special attack/speed, knock it out as soon as possible, even sacrificing your pokemon."
            " if choose to switch, you forfeit to take a move this turn and the opposing pokemon will definitely move first. Therefore, you should pay attention to speed, type-resistance and defense of your switch-in pokemon to bear the damage from the opposing pokemon."
            " And If the switch-in pokemon has a slower speed then the opposing pokemon, the opposing pokemon will move twice continuously."
        )

        system_prompt = system_prompt + macro_prompt

        # state_prompt = battle_prompt + micro_prompt + gimmick_prompt
        # state_action_prompt = action_prompt + gimmick_motivation_prompt + action_prompt_switch + action_prompt_move

        state_prompt = battle_prompt + micro_prompt + gimmick_prompt + state_prompt
        # state_action_prompt = action_prompt + action_prompt_switch + action_prompt_move
        state_action_prompt = (
            action_prompt
            + gimmick_motivation_prompt
            + action_prompt_switch
            + action_prompt_move
        )

    # print(system_prompt)
    # print(state_prompt)
    # print(state_action_prompt)
    # input()

    # state_action_prompt = action_prompt + action_prompt_list
    if return_actions:
        return (
            system_prompt,
            state_prompt,
            action_prompt,
            action_prompt_switch,
            action_prompt_move,
        )

        # print(system_prompt)
        # print(state_prompt)
        # print(state_action_prompt)
        # #input()

    return system_prompt, state_prompt, state_action_prompt


def state_translate(
    sim: LocalSim,
    battle: Battle,
    return_actions=False,
):

    n_turn = 5
    if "p1" in list(battle.team.keys())[0]:
        context_prompt = f"Historical turns:\n" + "\n".join(
            battle.battle_msg_history.split("[sep]")[-1 * (n_turn + 1) :]
        ).replace("p1a: ", "").replace("p2a:", "opposing").replace(
            "Player1", "You"
        ).replace(
            "Player2", "Opponent"
        )
    else:
        context_prompt = f"Historical turns:\n" + "\n".join(
            battle.battle_msg_history.split("[sep]")[-1 * (n_turn + 1) :]
        ).replace("p2a: ", "").replace("p1a:", "opposing").replace(
            "Player2", "You"
        ).replace(
            "Player1", "Opponent"
        )

    battle_prompt = context_prompt + " Current battle state:\n"

    # EXP-058: surface the current weather/terrain as a readable fact so the
    # model can apply its pretrained rules to this battle. Without this the
    # field state is only a damage-calc input (_apply_dynamic_calcs_to_move),
    # so e.g. a Swift Swim mon and "it is raining now" never get connected.
    field_label = _format_field_state(battle)
    if field_label:
        battle_prompt += field_label + "\n"

    # number of fainted pokemon
    opponent_fainted_num = 0
    for _, opponent_pokemon in battle.opponent_team.items():
        if opponent_pokemon.fainted:
            opponent_fainted_num += 1

    opponent_unfainted_num = 6 - opponent_fainted_num
    opponent_hp_fraction = round(
        battle.opponent_active_pokemon.current_hp
        / battle.opponent_active_pokemon.max_hp
        * 100
    )
    opponent_stats = battle.opponent_active_pokemon.calculate_stats(
        battle_format=sim.format
    )
    opponent_boosts = battle.opponent_active_pokemon._boosts
    active_stats = battle.active_pokemon.stats
    if active_stats["atk"] is None:
        active_stats = battle.active_pokemon.base_stats
    active_boosts = battle.active_pokemon._boosts
    opponent_status = battle.opponent_active_pokemon.status
    opponent_is_dynamax = battle.opponent_active_pokemon.is_dynamaxed

    # Type information
    opponent_type = ""

    opponent_type_list = []
    if battle.opponent_active_pokemon.type_1:
        type_1 = battle.opponent_active_pokemon.type_1.name
        opponent_type += type_1.capitalize()
        opponent_type_list.append(type_1)

        if battle.opponent_active_pokemon.type_2:
            type_2 = battle.opponent_active_pokemon.type_2.name
            opponent_type = opponent_type + " and " + type_2.capitalize()
            opponent_type_list.append(type_2)
    species = battle.opponent_active_pokemon.species
    if species == "polteageistantique":
        species = "polteageist"
    if battle.opponent_active_pokemon.ability:
        opponent_ability = battle.opponent_active_pokemon.ability
    elif species in sim.pokemon_ability_dict:
        opponent_ability = sim.pokemon_ability_dict[species][0]
    else:
        opponent_ability = ""

    if opponent_ability:
        try:
            ability_name = sim.ability_effect[opponent_ability]["name"]
            ability_effect = sim.ability_effect[opponent_ability]["effect"]
            opponent_ability = f"{ability_name}({ability_effect})"
        except:
            pass

    opponent_prompt = (
        f"Opponent has {opponent_unfainted_num} pokemons left.\n"
        + f"Opposing pokemon:{battle.opponent_active_pokemon.species},Type:{opponent_type},HP:{opponent_hp_fraction}%"
        + (
            f"Status:{sim.check_status(opponent_status)},"
            if sim.check_status(opponent_status)
            else ""
        )
        + (
            f"Attack:{opponent_stats['atk']},"
            if opponent_boosts["atk"] == 0
            else f"Attack:{round(opponent_stats['atk'] * sim.boost_multiplier('atk', opponent_boosts['atk']))}({opponent_boosts['atk']} stage boosted),"
        )
        + (
            f"Defense:{opponent_stats['def']},"
            if opponent_boosts["def"] == 0
            else f"Defense:{round(opponent_stats['def'] * sim.boost_multiplier('def', opponent_boosts['def']))}({opponent_boosts['def']} stage boosted),"
        )
        + (
            f"Special attack:{opponent_stats['spa']},"
            if opponent_boosts["spa"] == 0
            else f"Special attack:{round(opponent_stats['spa'] * sim.boost_multiplier('spa', opponent_boosts['spa']))}({opponent_boosts['spa']} stage boosted),"
        )
        + (
            f"Special defense:{opponent_stats['spd']},"
            if opponent_boosts["spd"] == 0
            else f"Special defense:{round(opponent_stats['spd'] * sim.boost_multiplier('spd', opponent_boosts['spd']))}({opponent_boosts['spd']} stage boosted),"
        )
        + (
            f"Speed:{opponent_stats['spe']},"
            if opponent_boosts["spe"] == 0
            else f"Speed:{round(opponent_stats['spe'] * sim.boost_multiplier('spe', opponent_boosts['spe']))}({opponent_boosts['spe']} stage boosted),"
        )
        + (f"Ability:{opponent_ability}" if opponent_ability else "")
    )
    opponent_speed = round(
        opponent_stats["spe"] * sim.boost_multiplier("spe", opponent_boosts["spe"])
    )

    team_move_type = []
    for move in battle.available_moves:
        if move.base_power > 0:
            team_move_type.append(move.type.name)

    for pokemon in battle.available_switches:
        for move in pokemon.moves.values():
            if move.base_power > 0:
                team_move_type.append(move.type.name)

    opponent_move_type_damage_prompt = move_type_damage_wrapper(
        battle.opponent_active_pokemon, sim.gen.type_chart, team_move_type
    )

    if opponent_move_type_damage_prompt:
        opponent_prompt = opponent_prompt + opponent_move_type_damage_prompt + "\n"

    # Opponent active pokemon move
    opponent_move_prompt = ""
    if battle.opponent_active_pokemon.moves:
        for move_id, opponent_move in battle.opponent_active_pokemon.moves.items():
            if opponent_move.base_power == 0:
                continue  # only count attack move

            # Dynamic move calculations for opponent's revealed moves
            opp_dtype, opp_dpower, _ = _apply_dynamic_calcs_to_move(
                opponent_move,
                battle,
                sim,
                battle.opponent_active_pokemon,
                battle.active_pokemon,
            )
            opp_base_power = (
                opp_dpower if opp_dpower is not None else opponent_move.base_power
            )

            if opponent_move.category.name == "SPECIAL":
                opponent_spa = opponent_stats["spa"] * sim.boost_multiplier(
                    "spa", opponent_boosts["spa"]
                )
                active_spd = active_stats["spd"] * sim.boost_multiplier(
                    "spd", active_boosts["spd"]
                )
                power = round(opponent_spa / active_spd * opp_base_power)

            elif opponent_move.category.name == "PHYSICAL":
                opponent_atk = opponent_stats["atk"] * sim.boost_multiplier(
                    "atk", opponent_boosts["atk"]
                )
                active_def = active_stats["atk"] * sim.boost_multiplier(
                    "atk", active_boosts["atk"]
                )
                power = round(opponent_atk / active_def * opp_base_power)
            else:
                power = 0

            opp_type_display = (
                opp_dtype if opp_dtype else opponent_move.type.name.capitalize()
            )
            opp_type_for_list = (
                opp_dtype.upper() if opp_dtype else opponent_move.type.name
            )

            opponent_move_prompt += (
                f"[{opponent_move.id},{opp_type_display},Power:{power}],"
            )
            opponent_type_list.append(opp_type_for_list)

    if opponent_move_prompt:
        opponent_prompt = (
            opponent_prompt
            + f"{battle.opponent_active_pokemon.species} used moves:"
            + opponent_move_prompt
        )

    possible_move_prompt = ""
    try:
        if species in sim.pokemon_move_dict:
            possible_move_list = list(sim.pokemon_move_dict[species].values())
            # possible_move_list.sort(key=lambda x: x[3], reverse=True)
            for move in possible_move_list:
                # if move[2]>0:
                possible_move_prompt = (
                    possible_move_prompt
                    + f"[{move[0]},{move[1].lower()},Power:{move[2]}],"
                )
                opponent_type_list.append(move[1].upper())
        else:
            possible_move_prompt = ""
    except:
        possible_move_prompt = ""

    if possible_move_prompt:
        opponent_prompt = (
            opponent_prompt
            + f"{battle.opponent_active_pokemon.species}'s all the possible attacks:"
            + possible_move_prompt
        )

    opponent_side_condition_list = (
        []
    )  # I should add the description for the side condition. and the status.
    for side_condition in battle.opponent_side_conditions:
        opponent_side_condition_list.append(
            " ".join(side_condition.name.lower().split("_"))
        )

    opponent_side_condition = ",".join(opponent_side_condition_list)
    if opponent_side_condition:
        opponent_prompt = (
            opponent_prompt
            + "Opponent team's side condition: "
            + opponent_side_condition
        )

    opponent_prompt += "\n"

    # The active pokemon
    active_hp_fraction = round(
        battle.active_pokemon.current_hp / battle.active_pokemon.max_hp * 100
    )
    active_status = battle.active_pokemon.status

    active_type = ""
    if battle.active_pokemon.type_1:
        active_type += battle.active_pokemon.type_1.name.capitalize()
        if battle.active_pokemon.type_2:
            active_type = (
                active_type + " and " + battle.active_pokemon.type_2.name.capitalize()
            )

    active_move_type_damage_prompt = move_type_damage_wrapper(
        battle.active_pokemon, sim.gen.type_chart, opponent_type_list
    )
    speed_active_stats = active_stats["spe"]
    if speed_active_stats == None:
        speed_active_stats = 0
    active_speed = round(
        speed_active_stats * sim.boost_multiplier("spe", active_boosts["spe"])
    )

    try:
        active_ability = sim.ability_effect[battle.active_pokemon.ability]["name"]
        ability_effect = sim.ability_effect[battle.active_pokemon.ability]["effect"]
    except:
        active_ability = battle.active_pokemon.ability
        ability_effect = ""

    # item
    if battle.active_pokemon.item:
        try:
            active_item = sim.item_effect[battle.active_pokemon.item]["name"]
            item_effect = sim.item_effect[battle.active_pokemon.item]["effect"]
            active_item = f"{active_item}({item_effect})"
        except:
            active_item = battle.active_pokemon.item
    else:
        active_item = ""

    active_pokemon_prompt = (
        f"Your current pokemon:{battle.active_pokemon.species},Type:{active_type},HP:{active_hp_fraction}%"
        + (
            f"Status:{sim.check_status(active_status)},"
            if sim.check_status(active_status)
            else ""
        )
        + (
            f"Attack:{active_stats['atk']},"
            if active_boosts["atk"] == 0
            else f"Attack:{round(active_stats['atk']*sim.boost_multiplier('atk', active_boosts['atk']))}({active_boosts['atk']} stage boosted),"
        )
        + (
            f"Defense:{active_stats['def']},"
            if active_boosts["def"] == 0
            else f"Defense:{round(active_stats['def']*sim.boost_multiplier('def', active_boosts['def']))}({active_boosts['def']} stage boosted),"
        )
        + (
            f"Special attack:{active_stats['spa']},"
            if active_boosts["spa"] == 0
            else f"Special attack:{round(active_stats['spa']*sim.boost_multiplier('spa', active_boosts['spa']))}({active_boosts['spa']} stage boosted),"
        )
        + (
            f"Special defense:{active_stats['spd']},"
            if active_boosts["spd"] == 0
            else f"Special defense:{round(active_stats['spd']*sim.boost_multiplier('spd', active_boosts['spd']))}({active_boosts['spd']} stage boosted),"
        )
        + (
            f"Speed:{active_stats['spe']}"
            if active_boosts["spe"] == 0
            else f"Speed:{round(active_stats['spe']*sim.boost_multiplier('spe', active_boosts['spe']))}({active_boosts['spe']} stage boosted),"
        )
        + (
            f"(slower than {battle.opponent_active_pokemon.species})."
            if active_speed < opponent_speed
            else f"(faster than {battle.opponent_active_pokemon.species})."
        )
        + (
            f"Ability:{active_ability}({ability_effect}),"
            if ability_effect
            else f"Ability:{active_ability},"
        )
        + (f"Item:{active_item}" if active_item else "")
    )

    if active_move_type_damage_prompt:
        active_pokemon_prompt = (
            active_pokemon_prompt + active_move_type_damage_prompt + "\n"
        )

    side_condition_list = []
    for side_condition in battle.side_conditions:

        side_condition_name = " ".join(side_condition.name.lower().split("_"))
        if side_condition == SideCondition.SPIKES:
            effect = " (cause damage to your pokémon when switch in except flying type)"
        elif side_condition == SideCondition.STEALTH_ROCK:
            effect = " (cause rock-type damage to your pokémon when switch in)"
        elif side_condition == SideCondition.STICKY_WEB:
            effect = " (reduce the speed stat of your pokémon when switch in)"
        elif side_condition == SideCondition.TOXIC_SPIKES:
            effect = " (cause your pokémon toxic when switch in)"
        else:
            effect = ""

        side_condition_name = side_condition_name + effect
        side_condition_list.append(side_condition_name)

    side_condition_prompt = ",".join(side_condition_list)

    if side_condition_prompt:
        active_pokemon_prompt = (
            active_pokemon_prompt
            + "Your team's side condition: "
            + side_condition_prompt
            + "\n"
        )

    # Move
    move_prompt = f"Your {battle.active_pokemon.species} has {len(battle.available_moves)} moves:\n"
    for i, move in enumerate(battle.available_moves):
        try:
            effect = sim.move_effect[move.id]
        except:
            effect = ""

        # Dynamic move calculations (only when both flags enabled)
        dtype, dpower, dynamic_info = _apply_dynamic_calcs_to_move(
            move,
            battle,
            sim,
            battle.active_pokemon,
            battle.opponent_active_pokemon,
        )

        # Use dynamic base_power if resolved, else static
        base_power = dpower if dpower is not None else move.base_power

        if move.category.name == "SPECIAL":
            active_spa = active_stats["spa"] * sim.boost_multiplier(
                "spa", active_boosts["spa"]
            )
            opponent_spd = opponent_stats["spd"] * sim.boost_multiplier(
                "spd", active_boosts["spd"]
            )
            power = round(active_spa / opponent_spd * base_power)
            move_category = ""
        elif move.category.name == "PHYSICAL":
            active_atk = active_stats["atk"] * sim.boost_multiplier(
                "atk", active_boosts["atk"]
            )
            opponent_def = opponent_stats["def"] * sim.boost_multiplier(
                "def", active_boosts["def"]
            )
            power = round(active_atk / opponent_def * base_power)
            move_category = ""
        else:
            move_category = move.category.name.capitalize()
            power = 0

        # Use dynamic type if resolved, else static
        move_type_display = dtype if dtype else move.type.name.capitalize()
        move_type_for_eff = dtype.upper() if dtype else move.type.name

        move_prompt += (
            f"Move:{move.id},Type:{move_type_display},"
            + (f"{move_category}-move," if move_category else "")
            + f"Power:{power},Acc:{round(move.accuracy * sim.boost_multiplier('accuracy', active_boosts['accuracy'])*100)}%"
        )

        if effect:
            move_prompt += f",Effect:{effect}"
        # whether is effective to the target.
        move_type_damage_prompt = move_type_damage_wrapper(
            battle.opponent_active_pokemon,
            sim.gen.type_chart,
            [move_type_for_eff],
        )
        if move_type_damage_prompt and move.base_power:
            move_prompt += f'({move_type_damage_prompt.split("is ")[-1][:-1]})'
        # dynamic flag annotations (only when enable_dynamic_flags is True)
        if getattr(sim, "enable_dynamic_flags", False):
            flag_text = format_flag_text(move)
            if flag_text:
                move_prompt += flag_text
        # dynamic info from calculations (e.g., "rain→Water/100BP")
        if dynamic_info:
            move_prompt += f",Dynamic:{dynamic_info}"
        move_prompt += "\n"

    move_choices = _labeled_move_choices(battle)
    action_prompt = f" Your current Pokemon: {battle.active_pokemon.species}.\nChoose only from the following action choices:\n"
    action_prompt_move = ""
    if len(move_choices) > 0:
        action_prompt_move = f"[<move_name>] = {move_choices}\n"

    # Switch
    switch_prompt = f"You have {len(battle.available_switches)} pokemons:\n"

    for i, pokemon in enumerate(battle.available_switches):

        type = ""
        if pokemon.type_1:
            type_1 = pokemon.type_1.name
            type += type_1.capitalize()
            if pokemon.type_2:
                type_2 = pokemon.type_2.name
                type = type + " and " + type_2.capitalize()
        if pokemon.max_hp == 0:
            pokemon._max_hp = 1
        hp_fraction = round(pokemon.current_hp / pokemon.max_hp * 100)

        stats = pokemon.stats
        if stats["atk"] is None:
            stats = pokemon.base_stats
        switch_move_prompt = f" Moves:"
        for _, move in pokemon.moves.items():
            if move.base_power == 0:
                continue  # only output attack move
            move_type_damage_prompt = move_type_damage_wrapper(
                battle.opponent_active_pokemon, sim.gen.type_chart, [move.type.name]
            )
            if "2x" in move_type_damage_prompt:
                damage_multiplier = "2"
            elif "4x" in move_type_damage_prompt:
                damage_multiplier = "4"
            elif "0.5x" in move_type_damage_prompt:
                damage_multiplier = "0.5"
            elif "0.25x" in move_type_damage_prompt:
                damage_multiplier = "0.25"
            elif "0x" in move_type_damage_prompt:
                damage_multiplier = "0"
            else:
                damage_multiplier = "1"

            switch_move_prompt += f"[{move.id},{move.type.name.capitalize()},{damage_multiplier}x damage],"

        if stats["spe"] < opponent_speed:
            speed_prompt = f"(slower than {battle.opponent_active_pokemon.species})."
        else:
            speed_prompt = f"(faster than {battle.opponent_active_pokemon.species})."

        switch_prompt += (
            f"Pokemon:{pokemon.species},Type:{type},HP:{hp_fraction}%,"
            + (
                f"Status:{sim.check_status(pokemon.status)}, "
                if sim.check_status(pokemon.status)
                else ""
            )
            + f"Attack:{stats['atk']},Defense:{stats['def']},Special attack:{stats['spa']},Special defense:{stats['spd']},Speed:{stats['spe']}"
            + speed_prompt
            + switch_move_prompt
        )

        pokemon_move_type_damage_prompt = move_type_damage_wrapper(
            pokemon, sim.gen.type_chart, opponent_type_list
        )  # for defense

        if pokemon_move_type_damage_prompt:
            switch_prompt = switch_prompt + pokemon_move_type_damage_prompt + "\n"
        else:
            switch_prompt += "\n"

    switch_choices = [pokemon.species for pokemon in battle.available_switches]
    action_prompt_switch = ""
    if len(switch_choices) > 0:
        action_prompt_switch = f"[<switch_pokemon_name>] = {switch_choices}\n"

    if battle.active_pokemon.fainted:  # passive switching

        system_prompt = (
            f"You are a pokemon battler in generation {sim.gen.gen} OU format Pokemon Showdown that targets to win the pokemon battle. Your {battle.active_pokemon.species} just fainted. Choose a suitable pokemon to continue the battle. Here are some tips:"
            " Compare the speeds of your pokemon to the opposing pokemon, which determines who take the move first."
            " Consider the defense state and type-resistance of your pokemon when its speed is lower than the opposing pokemon."
            " Consider the move-type advantage of your pokemon pokemon when its speed is higher than the opposing pokemon."
        )

        state_prompt = battle_prompt + opponent_prompt + switch_prompt
        state_action_prompt = action_prompt + action_prompt_switch

        return system_prompt, state_prompt, state_action_prompt

    else:  # take a move or active switch

        system_prompt = (
            f"You are a pokemon battler in generation {sim.gen.gen} OU format Pokemon Showdown that targets to win the pokemon battle. You can choose to take a move or switch in another pokemon. Here are some battle tips:"
            " Use status-boosting moves like swordsdance, calmmind, dragondance, nastyplot strategically. The boosting will be reset when pokemon switch out."
            " Set traps like stickyweb, spikes, toxicspikes, stealthrock strategically."
            " When face to a opponent is boosting or has already boosted its attack/special attack/speed, knock it out as soon as possible, even sacrificing your pokemon."
            " if choose to switch, you forfeit to take a move this turn and the opposing pokemon will definitely move first. Therefore, you should pay attention to speed, type-resistance and defense of your switch-in pokemon to bear the damage from the opposing pokemon."
            " And If the switch-in pokemon has a slower speed then the opposing pokemon, the opposing pokemon will move twice continuously."
        )

        system_prompt = system_prompt + sim.strategy

        state_prompt = (
            battle_prompt
            + opponent_prompt
            + active_pokemon_prompt
            + move_prompt
            + switch_prompt
        )
        state_action_prompt = action_prompt + action_prompt_move + action_prompt_switch

        return system_prompt, state_prompt, state_action_prompt


def get_opp_move_summary(
    pokemon: Pokemon,
    seen_moves: list[Move],
    potential_moves: list[Move],
    battle: Battle,
    sim: LocalSim,
    is_active: bool = False,
):
    switch_move_prompt = f" Seen Moves:"
    for move in seen_moves:
        # Apply dynamic type to opponent's observed/seen moves only
        opp_dtype, _, _ = _apply_dynamic_calcs_to_move(
            move, battle, sim, pokemon, battle.active_pokemon
        )
        opp_type_display = opp_dtype if opp_dtype else move.type.name.capitalize()
        opp_type_for_eff = opp_dtype.upper() if opp_dtype else move.type.name

        if move.base_power == 0:
            switch_move_prompt += f"[{move.id},{opp_type_display}],"
        #     continue # only output attack move
        else:
            move_type_damage_prompt = move_type_damage_wrapper(
                battle.active_pokemon, sim.gen.type_chart, [opp_type_for_eff]
            )
            if "2x" in move_type_damage_prompt:
                damage_multiplier = "2"
            elif "4x" in move_type_damage_prompt:
                damage_multiplier = "4"
            elif "0.5x" in move_type_damage_prompt:
                damage_multiplier = "0.5"
            elif "0.25x" in move_type_damage_prompt:
                damage_multiplier = "0.25"
            elif "0x" in move_type_damage_prompt:
                damage_multiplier = "0"
            else:
                damage_multiplier = "1"

            switch_move_prompt += (
                f"[{move.id},{opp_type_display},{damage_multiplier}x damage],"
            )
    switch_move_prompt += f" Potential Moves:"
    for move in potential_moves:
        if move.base_power == 0:
            switch_move_prompt += f"[{move.id},{move.type.name.capitalize()}],"
        else:
            move_type_damage_prompt = move_type_damage_wrapper(
                battle.active_pokemon, sim.gen.type_chart, [move.type.name]
            )
            if "2x" in move_type_damage_prompt:
                damage_multiplier = "2"
            elif "4x" in move_type_damage_prompt:
                damage_multiplier = "4"
            elif "0.5x" in move_type_damage_prompt:
                damage_multiplier = "0.5"
            elif "0.25x" in move_type_damage_prompt:
                damage_multiplier = "0.25"
            elif "0x" in move_type_damage_prompt:
                damage_multiplier = "0"
            else:
                damage_multiplier = "1"

            switch_move_prompt += f"[{move.id},{move.type.name.capitalize()},{damage_multiplier}x damage],"
    # print(switch_move_prompt)
    stats = pokemon.calculate_stats(battle_format=sim.format)
    active_stats = battle.active_pokemon.stats
    active_boosts = battle.active_pokemon.boosts
    speed_active_stats = active_stats["spe"]
    if speed_active_stats == None:
        speed_active_stats = 0
    active_speed = round(
        speed_active_stats * sim.boost_multiplier("spe", active_boosts["spe"])
    )
    speed_prompt = ""
    if stats["spe"] is not None:
        if stats["spe"] < active_speed:
            speed_prompt = f"(slower than {battle.active_pokemon.species})."
        else:
            speed_prompt = f"(faster than {battle.active_pokemon.species})."

    hp_fraction = round(pokemon.current_hp / pokemon.max_hp * 100)
    # Type information
    opponent_type = ""
    if pokemon.type_1:
        type_1 = pokemon.type_1.name
        opponent_type += type_1.capitalize()
        if pokemon.type_2:
            type_2 = pokemon.type_2.name
            opponent_type = opponent_type + " and " + type_2.capitalize()

    if pokemon.ability:
        opponent_ability = pokemon.ability
    elif pokemon.species in sim.pokemon_ability_dict:
        opponent_ability = sim.pokemon_ability_dict[pokemon.species][0]
    else:
        opponent_ability = ""

    if opponent_ability:
        try:
            ability_name = sim.ability_effect[opponent_ability]["name"]
            ability_effect = sim.ability_effect[opponent_ability]["effect"]
            opponent_ability = f"{ability_name}({ability_effect})"
        except:
            pass

    switch_prompt = (
        f"Pokemon:{pokemon.species},Type:{opponent_type},HP:{hp_fraction}%,"
        + (
            f"Status:{sim.check_status(pokemon.status)}, "
            if sim.check_status(pokemon.status)
            else ""
        )
        + f"Attack:{stats['atk']},Defense:{stats['def']},Special attack:{stats['spa']},Special defense:{stats['spd']},Speed:{stats['spe']}"
        + (f"Ability:{opponent_ability}" if opponent_ability else "")
        + speed_prompt
        + switch_move_prompt
    )

    if is_active:
        opponent_status = pokemon.status
        opponent_stats = stats
        opponent_boosts = pokemon._boosts
        opponent_prompt = (
            f"Opposing active pokemon:{battle.opponent_active_pokemon.species},Type:{opponent_type},HP:{hp_fraction}%"
            + (
                f"Status:{sim.check_status(opponent_status)},"
                if sim.check_status(opponent_status)
                else ""
            )
            + (
                f"Attack:{opponent_stats['atk']},"
                if opponent_boosts["atk"] == 0
                else f"Attack:{round(opponent_stats['atk'] * sim.boost_multiplier('atk', opponent_boosts['atk']))}({opponent_boosts['atk']} stage boosted),"
            )
            + (
                f"Defense:{opponent_stats['def']},"
                if opponent_boosts["def"] == 0
                else f"Defense:{round(opponent_stats['def'] * sim.boost_multiplier('def', opponent_boosts['def']))}({opponent_boosts['def']} stage boosted),"
            )
            + (
                f"Special attack:{opponent_stats['spa']},"
                if opponent_boosts["spa"] == 0
                else f"Special attack:{round(opponent_stats['spa'] * sim.boost_multiplier('spa', opponent_boosts['spa']))}({opponent_boosts['spa']} stage boosted),"
            )
            + (
                f"Special defense:{opponent_stats['spd']},"
                if opponent_boosts["spd"] == 0
                else f"Special defense:{round(opponent_stats['spd'] * sim.boost_multiplier('spd', opponent_boosts['spd']))}({opponent_boosts['spd']} stage boosted),"
            )
            + (
                f"Speed:{opponent_stats['spe']},"
                if opponent_boosts["spe"] == 0
                else f"Speed:{round(opponent_stats['spe'] * sim.boost_multiplier('spe', opponent_boosts['spe']))}({opponent_boosts['spe']} stage boosted),"
            )
            + (f"Ability:{opponent_ability}" if opponent_ability else "")
            + speed_prompt
            + switch_move_prompt
        )
        return opponent_prompt + "\n"

    return switch_prompt + "\n"


def get_opp_move_summary2(
    pokemon: Pokemon,
    seen_moves: list[Move],
    potential_moves: list[Move],
    battle: Battle,
    sim: LocalSim,
    is_active: bool = False,
    idx=0,
):
    # idx is the index of the pokemon on our team we are currently interested in
    # pokemon is the opponents pokemon we are currently analyzing

    # Check if active pokemon exists at the given index
    if battle.active_pokemon[idx] is None:
        return "No active Pokemon available at this position."

    switch_move_prompt = f" Seen Moves:"
    for move in seen_moves:
        # Apply dynamic type to opponent's observed/seen moves only
        opp_dtype, _, _ = _apply_dynamic_calcs_to_move(
            move, battle, sim, pokemon, battle.active_pokemon[idx]
        )
        opp_type_display = opp_dtype if opp_dtype else move.type.name.capitalize()
        opp_type_for_eff = opp_dtype.upper() if opp_dtype else move.type.name

        if move.base_power == 0:
            switch_move_prompt += f"[{move.id},{opp_type_display}],"
        #     continue # only output attack move
        else:
            move_type_damage_prompt = move_type_damage_wrapper(
                battle.active_pokemon[idx], sim.gen.type_chart, [opp_type_for_eff]
            )
            if "2x" in move_type_damage_prompt:
                damage_multiplier = "2"
            elif "4x" in move_type_damage_prompt:
                damage_multiplier = "4"
            elif "0.5x" in move_type_damage_prompt:
                damage_multiplier = "0.5"
            elif "0.25x" in move_type_damage_prompt:
                damage_multiplier = "0.25"
            elif "0x" in move_type_damage_prompt:
                damage_multiplier = "0"
            else:
                damage_multiplier = "1"

            switch_move_prompt += (
                f"[{move.id},{opp_type_display},{damage_multiplier}x damage],"
            )
    switch_move_prompt += f" Potential Moves:"
    for move in potential_moves:
        if move.base_power == 0:
            switch_move_prompt += f"[{move.id},{move.type.name.capitalize()}],"
        else:
            move_type_damage_prompt = move_type_damage_wrapper(
                battle.active_pokemon[idx], sim.gen.type_chart, [move.type.name]
            )
            if "2x" in move_type_damage_prompt:
                damage_multiplier = "2"
            elif "4x" in move_type_damage_prompt:
                damage_multiplier = "4"
            elif "0.5x" in move_type_damage_prompt:
                damage_multiplier = "0.5"
            elif "0.25x" in move_type_damage_prompt:
                damage_multiplier = "0.25"
            elif "0x" in move_type_damage_prompt:
                damage_multiplier = "0"
            else:
                damage_multiplier = "1"

            switch_move_prompt += f"[{move.id},{move.type.name.capitalize()},{damage_multiplier}x damage],"
    # print(switch_move_prompt)
    stats = pokemon.calculate_stats(battle_format=sim.format)
    active_stats = battle.active_pokemon[idx].stats
    active_boosts = battle.active_pokemon[idx].boosts
    speed_active_stats = active_stats["spe"]
    if speed_active_stats == None:
        speed_active_stats = 0
    active_speed = round(
        speed_active_stats * sim.boost_multiplier("spe", active_boosts["spe"])
    )
    speed_prompt = ""
    if stats["spe"] is not None:
        if stats["spe"] < active_speed:
            speed_prompt = f"(slower than {battle.active_pokemon[idx].species})."
        else:
            speed_prompt = f"(faster than {battle.active_pokemon[idx].species})."

    hp_fraction = round(pokemon.current_hp / pokemon.max_hp * 100)
    # Type information
    opponent_type = ""
    if pokemon.type_1:
        type_1 = pokemon.type_1.name
        opponent_type += type_1.capitalize()
        if pokemon.type_2:
            type_2 = pokemon.type_2.name
            opponent_type = opponent_type + " and " + type_2.capitalize()

    if pokemon.ability:
        opponent_ability = pokemon.ability
    elif pokemon.species in sim.pokemon_ability_dict:
        opponent_ability = sim.pokemon_ability_dict[pokemon.species][0]
    else:
        opponent_ability = ""

    if opponent_ability:
        try:
            ability_name = sim.ability_effect[opponent_ability]["name"]
            ability_effect = sim.ability_effect[opponent_ability]["effect"]
            opponent_ability = f"{ability_name}({ability_effect})"
        except:
            pass

    switch_prompt = (
        f"Pokemon:{pokemon.species},Type:{opponent_type},HP:{hp_fraction}%,"
        + (
            f"Status:{sim.check_status(pokemon.status)}, "
            if sim.check_status(pokemon.status)
            else ""
        )
        + f"Attack:{stats['atk']},Defense:{stats['def']},Special attack:{stats['spa']},Special defense:{stats['spd']},Speed:{stats['spe']}"
        + (f"Ability:{opponent_ability}" if opponent_ability else "")
        + speed_prompt
        + switch_move_prompt
    )

    if is_active:
        opponent_status = pokemon.status
        opponent_stats = stats
        opponent_boosts = pokemon._boosts
        opponent_prompt = (
            f"Opposing active pokemon:{pokemon.species},Type:{opponent_type},HP:{hp_fraction}%"
            + (
                f"Status:{sim.check_status(opponent_status)},"
                if sim.check_status(opponent_status)
                else ""
            )
            + (
                f"Attack:{opponent_stats['atk']},"
                if opponent_boosts["atk"] == 0
                else f"Attack:{round(opponent_stats['atk'] * sim.boost_multiplier('atk', opponent_boosts['atk']))}({opponent_boosts['atk']} stage boosted),"
            )
            + (
                f"Defense:{opponent_stats['def']},"
                if opponent_boosts["def"] == 0
                else f"Defense:{round(opponent_stats['def'] * sim.boost_multiplier('def', opponent_boosts['def']))}({opponent_boosts['def']} stage boosted),"
            )
            + (
                f"Special attack:{opponent_stats['spa']},"
                if opponent_boosts["spa"] == 0
                else f"Special attack:{round(opponent_stats['spa'] * sim.boost_multiplier('spa', opponent_boosts['spa']))}({opponent_boosts['spa']} stage boosted),"
            )
            + (
                f"Special defense:{opponent_stats['spd']},"
                if opponent_boosts["spd"] == 0
                else f"Special defense:{round(opponent_stats['spd'] * sim.boost_multiplier('spd', opponent_boosts['spd']))}({opponent_boosts['spd']} stage boosted),"
            )
            + (
                f"Speed:{opponent_stats['spe']},"
                if opponent_boosts["spe"] == 0
                else f"Speed:{round(opponent_stats['spe'] * sim.boost_multiplier('spe', opponent_boosts['spe']))}({opponent_boosts['spe']} stage boosted),"
            )
            + (f"Ability:{opponent_ability}" if opponent_ability else "")
            + speed_prompt
            + switch_move_prompt
        )
        return opponent_prompt + "\n"

    return switch_prompt + "\n"


def state_translate2(
    sim: LocalSim,
    battle: Battle,
    return_actions=False,
    return_choices=False,
):
    # init default to high elo player
    player_elo, opponent_elo = 1800, 1800
    for player in battle._players:
        if player["rating"] != "":
            if battle._player_role == player["player"]:
                player_elo = player["rating"]
            else:
                opponent_elo = player["rating"]
    player_elo, opponent_elo = 1800, 1200

    # get turn history
    battle_prompt = get_turn_summary(sim, battle, n_turn=16)

    # number of fainted pokemon
    opponent_fainted_num = 0
    for _, opponent_pokemon in battle.opponent_team.items():
        if opponent_pokemon.fainted:
            opponent_fainted_num += 1

    opponent_unfainted_num = 6 - opponent_fainted_num
    opponent_hp_fraction = round(
        battle.opponent_active_pokemon.current_hp
        / battle.opponent_active_pokemon.max_hp
        * 100
    )
    opponent_stats = battle.opponent_active_pokemon.calculate_stats(
        battle_format=sim.format
    )
    opponent_boosts = battle.opponent_active_pokemon._boosts
    active_stats = battle.active_pokemon.stats
    if active_stats["atk"] is None:
        active_stats = battle.active_pokemon.base_stats
    active_boosts = battle.active_pokemon._boosts
    opponent_status = battle.opponent_active_pokemon.status
    opponent_is_dynamax = battle.opponent_active_pokemon.is_dynamaxed

    # Type information
    opponent_type = ""

    opponent_type_list = []
    if battle.opponent_active_pokemon.type_1:
        type_1 = battle.opponent_active_pokemon.type_1.name
        opponent_type += type_1.capitalize()
        opponent_type_list.append(type_1)

        if battle.opponent_active_pokemon.type_2:
            type_2 = battle.opponent_active_pokemon.type_2.name
            opponent_type = opponent_type + " and " + type_2.capitalize()
            opponent_type_list.append(type_2)
    # species = battle.opponent_active_pokemon.species
    # if species == 'polteageistantique':
    #     species = 'polteageist'
    # if battle.opponent_active_pokemon.ability:
    #     opponent_ability = battle.opponent_active_pokemon.ability
    # elif species in sim.pokemon_ability_dict:
    #     opponent_ability = sim.pokemon_ability_dict[species][0]
    # else:
    #     opponent_ability = ""

    # if opponent_ability:
    #     try:
    #         ability_name = sim.ability_effect[opponent_ability]["name"]
    #         ability_effect = sim.ability_effect[opponent_ability]["effect"]
    #         opponent_ability = f"{ability_name}({ability_effect})"
    #     except:
    #         pass

    # opponent_prompt = (
    #         f"Opposing active pokemon:{battle.opponent_active_pokemon.species},Type:{opponent_type},HP:{opponent_hp_fraction}%" +
    #         (f"Status:{sim.check_status(opponent_status)}," if sim.check_status(opponent_status) else "") +
    #         (f"Attack:{opponent_stats['atk']}," if opponent_boosts['atk']==0 else f"Attack:{round(opponent_stats['atk'] * sim.boost_multiplier('atk', opponent_boosts['atk']))}({opponent_boosts['atk']} stage boosted),") +
    #         (f"Defense:{opponent_stats['def']}," if opponent_boosts['def']==0 else f"Defense:{round(opponent_stats['def'] * sim.boost_multiplier('def', opponent_boosts['def']))}({opponent_boosts['def']} stage boosted),") +
    #         (f"Special attack:{opponent_stats['spa']}," if opponent_boosts['spa']==0 else f"Special attack:{round(opponent_stats['spa'] * sim.boost_multiplier('spa', opponent_boosts['spa']))}({opponent_boosts['spa']} stage boosted),") +
    #         (f"Special defense:{opponent_stats['spd']}," if opponent_boosts['spd']==0 else f"Special defense:{round(opponent_stats['spd'] * sim.boost_multiplier('spd', opponent_boosts['spd']))}({opponent_boosts['spd']} stage boosted),") +
    #         (f"Speed:{opponent_stats['spe']}," if opponent_boosts['spe'] == 0 else f"Speed:{round(opponent_stats['spe'] * sim.boost_multiplier('spe', opponent_boosts['spe']))}({opponent_boosts['spe']} stage boosted),") +
    #         (f"Ability:{opponent_ability}" if opponent_ability else "")
    # )
    opponent_speed = round(
        opponent_stats["spe"] * sim.boost_multiplier("spe", opponent_boosts["spe"])
    )

    team_move_type = []
    for move in battle.available_moves:
        if move.base_power > 0:
            team_move_type.append(move.type.name)

    for pokemon in battle.available_switches:
        for move in pokemon.moves.values():
            if move.base_power > 0:
                team_move_type.append(move.type.name)

    opponent_prompt = "Opponent active pokemon:"
    moves_opp_str, moves_opp_possible_str = sim.get_opponent_current_moves(
        mon=battle.opponent_active_pokemon, return_separate=True
    )
    moves_opp = [
        Move(move_opp, sim.gen.gen)
        for move_opp in moves_opp_str
        if move_opp != "nothing"
    ]
    moves_opp_possible = []
    for move_opp in moves_opp_possible_str:
        if move_opp not in moves_opp_str and move_opp != "nothing":
            moves_opp_possible.append(Move(move_opp, sim.gen.gen))
    opponent_prompt += get_opp_move_summary(
        battle.opponent_active_pokemon, moves_opp, moves_opp_possible, battle, sim
    )

    opponent_move_type_damage_prompt = move_type_damage_wrapper(
        battle.opponent_active_pokemon, sim.gen.type_chart, team_move_type
    )

    if opponent_move_type_damage_prompt:
        opponent_prompt = opponent_prompt + opponent_move_type_damage_prompt + "\n"

    # Opponent active pokemon move
    # opponent_move_prompt = ""
    # print('ACTIVE OPPONENT POKEMON FOUND', battle.opponent_active_pokemon, battle.opponent_active_pokemon.moves)
    # if battle.opponent_active_pokemon.moves:
    #     for move_id, opponent_move in battle.opponent_active_pokemon.moves.items():
    #         if opponent_move.base_power == 0:
    #             opponent_move_prompt += f"[{opponent_move.id},{opponent_move.type.name.capitalize()}],"
    #             # continue # only count attack move
    #         else:
    #             if opponent_move.category.name == "SPECIAL":
    #                 opponent_spa = opponent_stats['spa'] * sim.boost_multiplier('spa', opponent_boosts['spa'])
    #                 active_spd = active_stats['spd'] * sim.boost_multiplier('spd', active_boosts['spd'])
    #                 power = round(opponent_spa / active_spd * opponent_move.base_power)

    #             elif opponent_move.category.name == "PHYSICAL":
    #                 opponent_atk = opponent_stats['atk'] * sim.boost_multiplier('atk', opponent_boosts['atk'])
    #                 active_def = active_stats['atk'] * sim.boost_multiplier('atk', active_boosts['atk'])
    #                 power = round(opponent_atk/active_def * opponent_move.base_power)
    #             else:
    #                 power = 0

    #             opponent_move_prompt += f"[{opponent_move.id},{opponent_move.type.name.capitalize()},Power:{power}],"
    #             opponent_type_list.append(opponent_move.type.name)

    # if opponent_move_prompt:
    #     opponent_prompt = opponent_prompt + f"{battle.opponent_active_pokemon.species} used moves:" + opponent_move_prompt

    # possible_move_prompt = ""
    # try:
    #     if species in sim.pokemon_move_dict:
    #         possible_move_list = list(sim.pokemon_move_dict[species].values())
    #         # possible_move_list.sort(key=lambda x: x[3], reverse=True)
    #         for move in possible_move_list:
    #             # if move[2]>0:
    #             possible_move_prompt = possible_move_prompt + f"[{move[0]},{move[1].lower()},Power:{move[2]}],"
    #             opponent_type_list.append(move[1].upper())
    #     else:
    #         possible_move_prompt = ""
    # except:
    #     possible_move_prompt = ""

    # if possible_move_prompt:
    #     opponent_prompt = opponent_prompt + f"{battle.opponent_active_pokemon.species}'s all the possible attacks:" + possible_move_prompt

    # opponent possible switches
    opponent_prompt += f"\nOpponent has {opponent_unfainted_num} pokemons left.\n"
    opponent_prompt += "Seen opponent pokemon:\n"
    for mon_opp in battle.opponent_team.values():
        if mon_opp.fainted or mon_opp.species == battle.opponent_active_pokemon.species:
            continue
        # moves
        moves_opp_str, moves_opp_possible_str = sim.get_opponent_current_moves(
            mon=mon_opp, return_separate=True
        )
        moves_opp = [
            Move(move_opp, sim.gen.gen)
            for move_opp in moves_opp_str
            if move_opp != "nothing"
        ]
        moves_opp_possible = []
        for move_opp in moves_opp_possible_str:
            if move_opp not in moves_opp_str and move_opp != "nothing":
                moves_opp_possible.append(Move(move_opp, sim.gen.gen))
        opponent_prompt += get_opp_move_summary(
            mon_opp, moves_opp, moves_opp_possible, battle, sim
        )

    # opponent side conditions
    opponent_side_condition_list = (
        []
    )  # I should add the description for the side condition. and the status.
    for side_condition in battle.opponent_side_conditions:
        opponent_side_condition_list.append(
            " ".join(side_condition.name.lower().split("_"))
        )

    opponent_side_condition = ",".join(opponent_side_condition_list)
    if opponent_side_condition:
        opponent_prompt = (
            opponent_prompt
            + "Opponent team's side condition: "
            + opponent_side_condition
        )

    opponent_prompt += "\n"

    # The active pokemon
    active_hp_fraction = round(
        battle.active_pokemon.current_hp / battle.active_pokemon.max_hp * 100
    )
    active_status = battle.active_pokemon.status

    active_type = ""
    if battle.active_pokemon.type_1:
        active_type += battle.active_pokemon.type_1.name.capitalize()
        if battle.active_pokemon.type_2:
            active_type = (
                active_type + " and " + battle.active_pokemon.type_2.name.capitalize()
            )

    active_move_type_damage_prompt = move_type_damage_wrapper(
        battle.active_pokemon, sim.gen.type_chart, opponent_type_list
    )
    speed_active_stats = active_stats["spe"]
    if speed_active_stats == None:
        speed_active_stats = 0
    active_speed = round(
        speed_active_stats * sim.boost_multiplier("spe", active_boosts["spe"])
    )

    try:
        active_ability = sim.ability_effect[battle.active_pokemon.ability]["name"]
        ability_effect = sim.ability_effect[battle.active_pokemon.ability]["effect"]
    except:
        active_ability = battle.active_pokemon.ability
        ability_effect = ""

    # item
    if battle.active_pokemon.item:
        try:
            active_item = sim.item_effect[battle.active_pokemon.item]["name"]
            item_effect = sim.item_effect[battle.active_pokemon.item]["effect"]
            active_item = f"{active_item}({item_effect})"
        except:
            active_item = battle.active_pokemon.item
    else:
        active_item = ""

    active_pokemon_prompt = (
        f"Your current pokemon:{battle.active_pokemon.species},Type:{active_type},HP:{active_hp_fraction}%"
        + (
            f"Status:{sim.check_status(active_status)},"
            if sim.check_status(active_status)
            else ""
        )
        + (
            f"Attack:{active_stats['atk']},"
            if active_boosts["atk"] == 0
            else f"Attack:{round(active_stats['atk']*sim.boost_multiplier('atk', active_boosts['atk']))}({active_boosts['atk']} stage boosted),"
        )
        + (
            f"Defense:{active_stats['def']},"
            if active_boosts["def"] == 0
            else f"Defense:{round(active_stats['def']*sim.boost_multiplier('def', active_boosts['def']))}({active_boosts['def']} stage boosted),"
        )
        + (
            f"Special attack:{active_stats['spa']},"
            if active_boosts["spa"] == 0
            else f"Special attack:{round(active_stats['spa']*sim.boost_multiplier('spa', active_boosts['spa']))}({active_boosts['spa']} stage boosted),"
        )
        + (
            f"Special defense:{active_stats['spd']},"
            if active_boosts["spd"] == 0
            else f"Special defense:{round(active_stats['spd']*sim.boost_multiplier('spd', active_boosts['spd']))}({active_boosts['spd']} stage boosted),"
        )
        + (
            f"Speed:{active_stats['spe']}"
            if active_boosts["spe"] == 0
            else f"Speed:{round(active_stats['spe']*sim.boost_multiplier('spe', active_boosts['spe']))}({active_boosts['spe']} stage boosted),"
        )
        + (
            f"(slower than {battle.opponent_active_pokemon.species})."
            if active_speed < opponent_speed
            else f"(faster than {battle.opponent_active_pokemon.species})."
        )
        + (
            f"Ability:{active_ability}({ability_effect}),"
            if ability_effect
            else f"Ability:{active_ability},"
        )
        + (f"Item:{active_item}" if active_item else "")
    )

    if active_move_type_damage_prompt:
        active_pokemon_prompt = (
            active_pokemon_prompt + active_move_type_damage_prompt + "\n"
        )

    side_condition_list = []
    for side_condition in battle.side_conditions:

        side_condition_name = " ".join(side_condition.name.lower().split("_"))
        if side_condition == SideCondition.SPIKES:
            effect = " (cause damage to your pokémon when switch in except flying type)"
        elif side_condition == SideCondition.STEALTH_ROCK:
            effect = " (cause rock-type damage to your pokémon when switch in)"
        elif side_condition == SideCondition.STICKY_WEB:
            effect = " (reduce the speed stat of your pokémon when switch in)"
        elif side_condition == SideCondition.TOXIC_SPIKES:
            effect = " (cause your pokémon toxic when switch in)"
        else:
            effect = ""

        side_condition_name = side_condition_name + effect
        side_condition_list.append(side_condition_name)

    side_condition_prompt = ",".join(side_condition_list)

    if side_condition_prompt:
        active_pokemon_prompt = (
            active_pokemon_prompt
            + "Your team's side condition: "
            + side_condition_prompt
            + "\n"
        )

    # Move
    move_prompt = f"Your {battle.active_pokemon.species} has {len(battle.available_moves)} moves:\n"
    for i, move in enumerate(battle.available_moves):
        try:
            effect = sim.move_effect[move.id]
        except:
            effect = ""

        # Dynamic move calculations (only when both flags enabled)
        dtype, dpower, dynamic_info = _apply_dynamic_calcs_to_move(
            move,
            battle,
            sim,
            battle.active_pokemon,
            battle.opponent_active_pokemon,
        )

        # Use dynamic base_power if resolved, else static
        base_power = dpower if dpower is not None else move.base_power

        if move.category.name == "SPECIAL":
            active_spa = active_stats["spa"] * sim.boost_multiplier(
                "spa", active_boosts["spa"]
            )
            opponent_spd = opponent_stats["spd"] * sim.boost_multiplier(
                "spd", active_boosts["spd"]
            )
            power = round(active_spa / opponent_spd * base_power)
            move_category = ""
        elif move.category.name == "PHYSICAL":
            active_atk = active_stats["atk"] * sim.boost_multiplier(
                "atk", active_boosts["atk"]
            )
            opponent_def = opponent_stats["def"] * sim.boost_multiplier(
                "def", active_boosts["def"]
            )
            power = round(active_atk / opponent_def * base_power)
            move_category = ""
        else:
            move_category = move.category.name.capitalize()
            power = 0

        # Use dynamic type if resolved, else static
        move_type_display = dtype if dtype else move.type.name.capitalize()
        move_type_for_eff = dtype.upper() if dtype else move.type.name

        move_prompt += (
            f"Move:{move.id},Type:{move_type_display},"
            + (f"{move_category}-move," if move_category else "")
            + f"Power:{power},Acc:{round(move.accuracy * sim.boost_multiplier('accuracy', active_boosts['accuracy'])*100)}%"
        )

        if effect:
            move_prompt += f",Effect:{effect}"
        # whether is effective to the target.
        move_type_damage_prompt = move_type_damage_wrapper(
            battle.opponent_active_pokemon,
            sim.gen.type_chart,
            [move_type_for_eff],
        )
        if move_type_damage_prompt and move.base_power:
            move_prompt += f'({move_type_damage_prompt.split("is ")[-1][:-1]})'
        # dynamic flag annotations (only when enable_dynamic_flags is True)
        if getattr(sim, "enable_dynamic_flags", False):
            flag_text = format_flag_text(move)
            if flag_text:
                move_prompt += flag_text
        # dynamic info from calculations (e.g., "rain→Water/100BP")
        if dynamic_info:
            move_prompt += f",Dynamic:{dynamic_info}"
        move_prompt += "\n"

    move_choices = _labeled_move_choices(battle)
    action_prompt = f" Your current Pokemon: {battle.active_pokemon.species}.\nChoose only from the following action choices:\n"
    action_prompt_move = ""
    if len(move_choices) > 0:
        action_prompt_move = f"[<move_name>] = {move_choices}\n"

    # TODO: add dynamax option to move_choices, max moves need to be translated

    # Switch
    switch_prompt = f"You have {len(battle.available_switches)} pokemons:\n"

    for i, pokemon in enumerate(battle.available_switches):
        if battle.active_pokemon.species == pokemon.species:
            continue

        type = ""
        if pokemon.type_1:
            type_1 = pokemon.type_1.name
            type += type_1.capitalize()
            if pokemon.type_2:
                type_2 = pokemon.type_2.name
                type = type + " and " + type_2.capitalize()
        if pokemon.max_hp == 0:
            pokemon._max_hp = 1
        hp_fraction = round(pokemon.current_hp / pokemon.max_hp * 100)

        stats = pokemon.stats
        if stats["atk"] is None:
            stats = pokemon.base_stats
        switch_move_prompt = f" Moves:"
        for _, move in pokemon.moves.items():
            if move.base_power == 0:
                switch_move_prompt += f"[{move.id},{move.type.name.capitalize()}],"
            #     continue # only output attack move
            else:
                move_type_damage_prompt = move_type_damage_wrapper(
                    battle.opponent_active_pokemon, sim.gen.type_chart, [move.type.name]
                )
                if "2x" in move_type_damage_prompt:
                    damage_multiplier = "2"
                elif "4x" in move_type_damage_prompt:
                    damage_multiplier = "4"
                elif "0.5x" in move_type_damage_prompt:
                    damage_multiplier = "0.5"
                elif "0.25x" in move_type_damage_prompt:
                    damage_multiplier = "0.25"
                elif "0x" in move_type_damage_prompt:
                    damage_multiplier = "0"
                else:
                    damage_multiplier = "1"

                switch_move_prompt += f"[{move.id},{move.type.name.capitalize()},{damage_multiplier}x damage],"
        # print(switch_move_prompt)
        if stats["spe"] < opponent_speed:
            speed_prompt = f"(slower than {battle.opponent_active_pokemon.species})."
        else:
            speed_prompt = f"(faster than {battle.opponent_active_pokemon.species})."

        switch_prompt += (
            f"Pokemon:{pokemon.species},Type:{type},HP:{hp_fraction}%,"
            + (
                f"Status:{sim.check_status(pokemon.status)}, "
                if sim.check_status(pokemon.status)
                else ""
            )
            + f"Attack:{stats['atk']},Defense:{stats['def']},Special attack:{stats['spa']},Special defense:{stats['spd']},Speed:{stats['spe']}"
            + speed_prompt
            + switch_move_prompt
        )
        # print(switch_prompt)
        pokemon_move_type_damage_prompt = move_type_damage_wrapper(
            pokemon, sim.gen.type_chart, opponent_type_list
        )  # for defense

        if pokemon_move_type_damage_prompt:
            switch_prompt += pokemon_move_type_damage_prompt + "\n"
        else:
            switch_prompt += "\n"

    switch_choices = [pokemon.species for pokemon in battle.available_switches]
    if battle.active_pokemon.species in switch_choices:
        switch_choices.remove(battle.active_pokemon.species)
    action_prompt_switch = ""
    if len(switch_choices) > 0:
        action_prompt_switch = f"[<switch_pokemon_name>] = {switch_choices}\n"

    if battle.active_pokemon.fainted:  # passive switching

        system_prompt = (
            f"You are a pokemon battler in generation {sim.gen.gen} OU format Pokemon Showdown that targets to win the pokemon battle. Your {battle.active_pokemon.species} just fainted. Choose a suitable pokemon to continue the battle. Here are some tips:"
            " Compare the speeds of your pokemon to the opposing pokemon, which determines who take the move first."
            " Consider the defense state and type-resistance of your pokemon when its speed is lower than the opposing pokemon."
            " Consider the move-type advantage of your pokemon pokemon when its speed is higher than the opposing pokemon."
            f" Player elo is {player_elo}. Player is P2. Opponent elo is {opponent_elo}. Opponent is P1.\n"
        )

        state_prompt = battle_prompt + opponent_prompt + switch_prompt
        state_action_prompt = action_prompt + action_prompt_switch

    else:  # take a move or active switch

        system_prompt = (
            f"You are a pokemon battler in generation {sim.gen.gen} OU format Pokemon Showdown that targets to win the pokemon battle. You can choose to take a move or switch in another pokemon. Here are some battle tips:"
            " Use status-boosting moves like swordsdance, calmmind, dragondance, nastyplot strategically. The boosting will be reset when pokemon switch out."
            " Set traps like stickyweb, spikes, toxicspikes, stealthrock strategically."
            " When face to a opponent is boosting or has already boosted its attack/special attack/speed, knock it out as soon as possible, even sacrificing your pokemon."
            " if choose to switch, you forfeit to take a move this turn and the opposing pokemon will definitely move first. Therefore, you should pay attention to speed, type-resistance and defense of your switch-in pokemon to bear the damage from the opposing pokemon."
            " And If the switch-in pokemon has a slower speed then the opposing pokemon, the opposing pokemon will move twice continuously."
            f" Player elo is {player_elo}. Player is P2. Opponent elo is {opponent_elo}. Opponent is P1.\n"
        )

        system_prompt = system_prompt + sim.strategy

        state_prompt = (
            battle_prompt
            + opponent_prompt
            + active_pokemon_prompt
            + move_prompt
            + switch_prompt
        )
        state_action_prompt = action_prompt + action_prompt_move + action_prompt_switch

    if return_actions:
        return (
            system_prompt,
            state_prompt,
            action_prompt,
            action_prompt_switch,
            action_prompt_move,
        )
    if return_choices:
        return system_prompt, state_prompt, action_prompt, switch_choices, move_choices

    return system_prompt, state_prompt, state_action_prompt


def state_translate3(
    sim: LocalSim,
    battle: Battle,
    return_actions=False,
    return_choices=False,
    next_action=None,
    idx=0,
):
    # pass in the idx of the pokemon we are looking at
    # determine the battle state for the pokemon -> type, speed, move, etc
    # we should add information about the other allied pokemon?

    # Check if active pokemon exists at the given index

    # init default to high elo player
    player_elo, opponent_elo = 1800, 1800
    for player in battle._players:
        if player["rating"] != "":
            if battle._player_role == player["player"]:
                player_elo = player["rating"]
            else:
                opponent_elo = player["rating"]
    player_elo, opponent_elo = 1800, 1200

    # get turn history
    battle_prompt = get_turn_summary(sim, battle, n_turn=16)

    # number of fainted pokemon
    opponent_fainted_num = 0
    for _, opponent_pokemon in battle.opponent_team.items():
        if opponent_pokemon.fainted:
            opponent_fainted_num += 1

    opponent_unfainted_num = 4 - opponent_fainted_num  # 4 instead of 6 for vgc\
    opponent_hp_fractions = []
    opponent_stats = []
    opponent_boosts = []
    opponent_status = []
    opponent_is_dynamax = []
    for mon in battle.opponent_active_pokemon:
        if mon is not None:
            opponent_hp_fractions.append(round(mon.current_hp / mon.max_hp * 100))
            opponent_stats.append(mon.calculate_stats(battle_format=sim.format))
            opponent_boosts.append(mon._boosts)
            opponent_status.append(mon.status)
            opponent_is_dynamax.append(mon.is_dynamaxed)

    # Type information
    opponent_type_list = []
    opponent_type = ""
    for mon in battle.opponent_active_pokemon:
        if mon is not None:
            if mon.type_1:
                type_1 = mon.type_1.name
                opponent_type += type_1.capitalize()
                opponent_type_list.append(type_1)
                if mon.type_2:
                    type_2 = mon.type_2.name
                    opponent_type = opponent_type + " and " + type_2.capitalize()
                    opponent_type_list.append(type_2)

    # Safely compute opponent speed for this slot
    opp_mon = (
        battle.opponent_active_pokemon[idx]
        if idx < len(battle.opponent_active_pokemon)
        else None
    )
    if opp_mon is not None:
        opp_stats_slot = opp_mon.calculate_stats(battle_format=sim.format)
        opp_boosts_slot = opp_mon._boosts
        opponent_speed = round(
            opp_stats_slot["spe"] * sim.boost_multiplier("spe", opp_boosts_slot["spe"])
        )
    else:
        opponent_speed = 0

    # we want to only work with one of our active pokemon at a time
    team_move_type = []
    for move in battle.available_moves[idx]:
        if move.base_power > 0:
            team_move_type.append(move.type.name)

    for pokemon in battle.available_switches[idx]:
        for move in pokemon.moves.values():
            if move.base_power > 0:
                team_move_type.append(move.type.name)

    opponent_prompt = "Opponent active pokemon:"
    for pokemon in battle.opponent_active_pokemon:
        if pokemon is None:
            continue
        moves_opp_str, moves_opp_possible_str = sim.get_opponent_current_moves(
            mon=pokemon, return_separate=True
        )
        moves_opp = [
            Move(move_opp, sim.gen.gen)
            for move_opp in moves_opp_str
            if move_opp != "nothing"
        ]
        moves_opp_possible = []
        for move_opp in moves_opp_possible_str:
            if move_opp not in moves_opp_str and move_opp != "nothing":
                moves_opp_possible.append(Move(move_opp, sim.gen.gen))
        opponent_prompt += get_opp_move_summary2(
            pokemon, moves_opp, moves_opp_possible, battle, sim, idx=idx
        )

        opponent_move_type_damage_prompt = move_type_damage_wrapper(
            pokemon, sim.gen.type_chart, team_move_type
        )

        if opponent_move_type_damage_prompt:
            opponent_prompt = opponent_prompt + opponent_move_type_damage_prompt + "\n"

    opponent_prompt += f"\nOpponent has {opponent_unfainted_num} pokemons left.\n"
    opponent_prompt += "Seen opponent pokemon:\n"
    for mon_opp in battle.opponent_team.values():
        if (
            mon_opp.fainted
            or mon_opp is None
            or any(
                (pokemon is not None) and (mon_opp.species == pokemon.species)
                for pokemon in battle.opponent_active_pokemon
            )
        ):
            continue
        moves_opp_str, moves_opp_possible_str = sim.get_opponent_current_moves(
            mon=mon_opp, return_separate=True
        )
        moves_opp = [
            Move(move_opp, sim.gen.gen)
            for move_opp in moves_opp_str
            if move_opp != "nothing"
        ]
        moves_opp_possible = []
        for move_opp in moves_opp_possible_str:
            if move_opp not in moves_opp_str and move_opp != "nothing":
                moves_opp_possible.append(Move(move_opp, sim.gen.gen))
        opponent_prompt += get_opp_move_summary2(
            mon_opp, moves_opp, moves_opp_possible, idx=idx, battle=battle, sim=sim
        )

    # NO CHANGES HERE
    # opponent side conditions
    opponent_side_condition_list = (
        []
    )  # I should add the description for the side condition. and the status.
    for side_condition in battle.opponent_side_conditions:
        opponent_side_condition_list.append(
            " ".join(side_condition.name.lower().split("_"))
        )

    opponent_side_condition = ",".join(opponent_side_condition_list)
    if opponent_side_condition:
        opponent_prompt = (
            opponent_prompt
            + "Opponent team's side condition: "
            + opponent_side_condition
        )

    opponent_prompt += "\n"
    speed_prompt = ""

    # Initialize active_pokemon_prompt to avoid None reference error
    active_pokemon_prompt = ""

    # The active pokemon, if battle.force_switch[idx], we can skip all this and just move on to switching out
    if not battle.force_switch[idx] and battle.active_pokemon[idx] is not None:
        active_stats = battle.active_pokemon[idx].stats
        if active_stats["atk"] is None:
            active_stats = battle.active_pokemon[idx].base_stats
        active_boosts = battle.active_pokemon[idx]._boosts

        active_hp_fraction = round(
            battle.active_pokemon[idx].current_hp
            / battle.active_pokemon[idx].max_hp
            * 100
        )
        active_status = battle.active_pokemon[idx].status

        active_type = ""
        if battle.active_pokemon[idx].type_1:
            active_type += battle.active_pokemon[idx].type_1.name.capitalize()
            if battle.active_pokemon[idx].type_2:
                active_type = (
                    active_type
                    + " and "
                    + battle.active_pokemon[idx].type_2.name.capitalize()
                )

        active_move_type_damage_prompt = move_type_damage_wrapper(
            battle.active_pokemon[idx], sim.gen.type_chart, opponent_type_list
        )
        speed_active_stats = active_stats["spe"]
        if speed_active_stats == None:
            speed_active_stats = 0
        active_speed = round(
            speed_active_stats * sim.boost_multiplier("spe", active_boosts["spe"])
        )

        try:
            active_ability = sim.ability_effect[battle.active_pokemon[idx].ability][
                "name"
            ]
            ability_effect = sim.ability_effect[battle.active_pokemon[idx].ability][
                "effect"
            ]
        except:
            active_ability = battle.active_pokemon[idx].ability
            ability_effect = ""

        # item
        if battle.active_pokemon[idx].item:
            try:
                active_item = sim.item_effect[battle.active_pokemon[idx].item]["name"]
                item_effect = sim.item_effect[battle.active_pokemon[idx].item]["effect"]
                active_item = f"{active_item}({item_effect})"
            except:
                active_item = battle.active_pokemon[idx].item
        else:
            active_item = ""

        speed_prompt = ""
        for mon in battle.opponent_active_pokemon:
            if mon is None:
                continue
            speed_prompt += (
                f"(slower than {mon.species})."
                if active_speed < opponent_speed
                else f"(faster than {mon.species})."
            )

        active_pokemon_prompt = (
            f"Your current pokemon:{battle.active_pokemon[idx].species},Type:{active_type},HP:{active_hp_fraction}%"
            + (
                f"Status:{sim.check_status(active_status)},"
                if sim.check_status(active_status)
                else ""
            )
            + (
                f"Attack:{active_stats['atk']},"
                if active_boosts["atk"] == 0
                else f"Attack:{round(active_stats['atk']*sim.boost_multiplier('atk', active_boosts['atk']))}({active_boosts['atk']} stage boosted),"
            )
            + (
                f"Defense:{active_stats['def']},"
                if active_boosts["def"] == 0
                else f"Defense:{round(active_stats['def']*sim.boost_multiplier('def', active_boosts['def']))}({active_boosts['def']} stage boosted),"
            )
            + (
                f"Special attack:{active_stats['spa']},"
                if active_boosts["spa"] == 0
                else f"Special attack:{round(active_stats['spa']*sim.boost_multiplier('spa', active_boosts['spa']))}({active_boosts['spa']} stage boosted),"
            )
            + (
                f"Special defense:{active_stats['spd']},"
                if active_boosts["spd"] == 0
                else f"Special defense:{round(active_stats['spd']*sim.boost_multiplier('spd', active_boosts['spd']))}({active_boosts['spd']} stage boosted),"
            )
            + (
                f"Speed:{active_stats['spe']}"
                if active_boosts["spe"] == 0
                else f"Speed:{round(active_stats['spe']*sim.boost_multiplier('spe', active_boosts['spe']))}({active_boosts['spe']} stage boosted),"
            )
            + speed_prompt
            + (
                f"Ability:{active_ability}({ability_effect}),"
                if ability_effect
                else f"Ability:{active_ability},"
            )
            + (f"Item:{active_item}" if active_item else "")
        )

        if active_move_type_damage_prompt:
            active_pokemon_prompt = (
                active_pokemon_prompt + active_move_type_damage_prompt + "\n"
            )

    # NO CHANGES HERE
    side_condition_list = []
    for side_condition in battle.side_conditions:

        side_condition_name = " ".join(side_condition.name.lower().split("_"))
        if side_condition == SideCondition.SPIKES:
            effect = " (cause damage to your pokémon when switch in except flying type)"
        elif side_condition == SideCondition.STEALTH_ROCK:
            effect = " (cause rock-type damage to your pokémon when switch in)"
        elif side_condition == SideCondition.STICKY_WEB:
            effect = " (reduce the speed stat of your pokémon when switch in)"
        elif side_condition == SideCondition.TOXIC_SPIKES:
            effect = " (cause your pokémon toxic when switch in)"
        else:
            effect = ""

        side_condition_name = side_condition_name + effect
        side_condition_list.append(side_condition_name)

    side_condition_prompt = ",".join(side_condition_list)

    if side_condition_prompt:
        active_pokemon_prompt = (
            active_pokemon_prompt
            + "Your team's side condition: "
            + side_condition_prompt
            + "\n"
        )

    # Move, if battle.force_switch[idx], we can skip all this and just move on to switching out
    if not battle.force_switch[idx] and battle.active_pokemon[idx] is not None:
        move_prompt = f"Your {battle.active_pokemon[idx].species} has {len(battle.available_moves[idx])} moves:\n"
        for i, move in enumerate(battle.available_moves[idx]):

            try:
                effect = sim.move_effect[move.id]
            except:
                effect = ""

            # Dynamic move calculations (only when both flags enabled)
            # For VGC, use the first non-None opponent as target
            opp_target = None
            for mon in battle.opponent_active_pokemon:
                if mon is not None:
                    opp_target = mon
                    break
            dtype, dpower, dynamic_info = _apply_dynamic_calcs_to_move(
                move,
                battle,
                sim,
                battle.active_pokemon[idx],
                opp_target,
            )

            # Use dynamic base_power if resolved, else static
            base_power = dpower if dpower is not None else move.base_power

            if move.category.name == "SPECIAL":
                active_spa = active_stats["spa"] * sim.boost_multiplier(
                    "spa", active_boosts["spa"]
                )
                opponent_spd = [
                    opp_stats["spd"] * sim.boost_multiplier("spd", active_boosts["spd"])
                    for opp_stats in opponent_stats
                ]
                power = [round(active_spa / spd * base_power) for spd in opponent_spd]
                move_category = ""
            elif move.category.name == "PHYSICAL":
                active_atk = active_stats["atk"] * sim.boost_multiplier(
                    "atk", active_boosts["atk"]
                )
                opponent_def = [
                    opp_stats["def"] * sim.boost_multiplier("def", active_boosts["def"])
                    for opp_stats in opponent_stats
                ]
                power = [
                    round(active_atk / defense * base_power) for defense in opponent_def
                ]
                move_category = ""
            else:
                move_category = move.category.name.capitalize()
                power = 0

            # Use dynamic type if resolved, else static
            move_type_display = dtype if dtype else move.type.name.capitalize()
            move_type_for_eff = dtype.upper() if dtype else move.type.name

            move_prompt += (
                f"Move:{move.id},Type:{move_type_display},"
                + (f"{move_category}-move," if move_category else "")
                + f"Power:{power},Acc:{round(move.accuracy * sim.boost_multiplier('accuracy', active_boosts['accuracy'])*100)}%"
            )

            if effect:
                move_prompt += f",Effect:{effect}"
            # whether is effective to the target.
            move_type_damage_prompt = ""
            for mon in battle.opponent_active_pokemon:
                if mon is None:
                    continue
                move_type_damage_prompt += (
                    move_type_damage_wrapper(
                        mon, sim.gen.type_chart, [move_type_for_eff]
                    )
                    + "\n"
                )
            if move_type_damage_prompt and move.base_power:
                move_prompt += f'({move_type_damage_prompt.split("is ")[-1][:-1]})'
            # dynamic flag annotations (only when enable_dynamic_flags is True)
            if getattr(sim, "enable_dynamic_flags", False):
                flag_text = format_flag_text(move)
                if flag_text:
                    move_prompt += flag_text
            # dynamic info from calculations (e.g., "rain→Water/100BP")
            if dynamic_info:
                move_prompt += f",Dynamic:{dynamic_info}"
            move_prompt += "\n"

        moves = battle.available_moves[idx]
        action_prompt = f" Your current Pokemon: {battle.active_pokemon[idx].species}.\nChoose only from the following action choices:\n"
        action_prompt_move = ""

        if moves:
            move_choices = [f"{move.id} (target: {move.target})" for move in moves]
            action_prompt_move = f"[<move_name>] = {move_choices}\n"

    # Switch
    switch_prompt = f"You have {len(battle.available_switches[idx])} pokemons:\n"

    for i, pokemon in enumerate(battle.available_switches[idx]):
        if battle.active_pokemon[idx] is not None:
            if battle.active_pokemon[idx].species == pokemon.species:
                continue

        type = ""
        if pokemon.type_1:
            type_1 = pokemon.type_1.name
            type += type_1.capitalize()
            if pokemon.type_2:
                type_2 = pokemon.type_2.name
                type = type + " and " + type_2.capitalize()
        if pokemon.max_hp == 0:
            pokemon._max_hp = 1
        hp_fraction = round(pokemon.current_hp / pokemon.max_hp * 100)

        stats = pokemon.stats
        if stats["atk"] is None:
            stats = pokemon.base_stats
        switch_move_prompt = f" Moves:"
        for _, move in pokemon.moves.items():
            if move.base_power == 0:
                switch_move_prompt += f"[{move.id},{move.type.name.capitalize()}],"
            #     continue # only output attack move
            else:
                move_type_damage_prompt = ""
                for mon in battle.opponent_active_pokemon:
                    if mon is None:
                        continue
                    move_type_damage_prompt += (
                        move_type_damage_wrapper(
                            mon, sim.gen.type_chart, [move.type.name]
                        )
                        + "\n"
                    )
                if "2x" in move_type_damage_prompt:
                    damage_multiplier = "2"
                elif "4x" in move_type_damage_prompt:
                    damage_multiplier = "4"
                elif "0.5x" in move_type_damage_prompt:
                    damage_multiplier = "0.5"
                elif "0.25x" in move_type_damage_prompt:
                    damage_multiplier = "0.25"
                elif "0x" in move_type_damage_prompt:
                    damage_multiplier = "0"
                else:
                    damage_multiplier = "1"

                switch_move_prompt += f"[{move.id},{move.type.name.capitalize()},{damage_multiplier}x damage],"
        # print(switch_move_prompt)
        # if stats['spe'] < opponent_speed:
        #    speed_prompt = f"(slower than {battle.opponent_active_pokemon.species})."
        # else:
        #    speed_prompt = f"(faster than {battle.opponent_active_pokemon.species})."
        # TODO: figure out speed prompt
        switch_prompt += (
            f"Pokemon:{pokemon.species},Type:{type},HP:{hp_fraction}%,"
            + (
                f"Status:{sim.check_status(pokemon.status)}, "
                if sim.check_status(pokemon.status)
                else ""
            )
            + f"Attack:{stats['atk']},Defense:{stats['def']},Special attack:{stats['spa']},Special defense:{stats['spd']},Speed:{stats['spe']}"
            + speed_prompt
            + switch_move_prompt
        )
        # print(switch_prompt)
        pokemon_move_type_damage_prompt = move_type_damage_wrapper(
            pokemon, sim.gen.type_chart, opponent_type_list
        )  # for defense

        if pokemon_move_type_damage_prompt:
            switch_prompt += pokemon_move_type_damage_prompt + "\n"
        else:
            switch_prompt += "\n"

    switch_choices = [
        pokemon.species
        for pokemon in battle.available_switches[idx]
        if pokemon.species
        not in [
            action.order.species
            for action in next_action
            if action is not None
            and not isinstance(action, DefaultBattleOrder)
            and isinstance(action.order, Pokemon)
        ]
    ]
    # switch_choices = [pokemon.species for pokemon in battle.available_switches[idx]]
    if (
        not (battle.active_pokemon[idx] is None)
        and battle.active_pokemon[idx].species in switch_choices
    ):
        switch_choices.remove(battle.active_pokemon[idx].species)
    action_prompt_switch = ""
    if len(switch_choices) > 0:
        action_prompt_switch = f"[<switch_pokemon_name>] = {switch_choices}\n"

    if (
        battle.force_switch[idx]
        or battle.active_pokemon[idx] is None
        or battle.active_pokemon[idx].fainted
    ):  # passive switching
        action_prompt = f" Your current Pokemon: has fainted.\nChoose only from the following action choices:\n"
        system_prompt = (
            f"You are a pokemon battler in generation {sim.gen.gen} VGC format Pokemon Showdown that targets to win the pokemon battle. Your active pokemon just fainted. Choose a suitable pokemon to continue the battle. Here are some tips:"
            " Compare the speeds of your pokemon to the opposing pokemon, which determines who take the move first."
            " Consider the defense state and type-resistance of your pokemon when its speed is lower than the opposing pokemon."
            " Consider the move-type advantage of your pokemon pokemon when its speed is higher than the opposing pokemon."
            f" Player elo is {player_elo}. Player is P2. Opponent elo is {opponent_elo}. Opponent is P1.\n"
        )

        state_prompt = battle_prompt + opponent_prompt + switch_prompt
        state_action_prompt = action_prompt + action_prompt_switch

    else:  # take a move or active switch

        system_prompt = (
            f"You are a pokemon battler in generation {sim.gen.gen} VGC format Pokemon Showdown that targets to win the pokemon battle. You can choose to take a move or switch in another pokemon. Here are some battle tips:"
            " Use status-boosting moves like swordsdance, calmmind, dragondance, nastyplot strategically. The boosting will be reset when pokemon switch out."
            " Set traps like stickyweb, spikes, toxicspikes, stealthrock strategically."
            " When face to a opponent is boosting or has already boosted its attack/special attack/speed, knock it out as soon as possible, even sacrificing your pokemon."
            " if choose to switch, you forfeit to take a move this turn and the opposing pokemon will definitely move first. Therefore, you should pay attention to speed, type-resistance and defense of your switch-in pokemon to bear the damage from the opposing pokemon."
            " And If the switch-in pokemon has a slower speed then the opposing pokemon, the opposing pokemon will move twice continuously."
            " If the selected move requires a target (target: normal or target:any), choose a valid target number (1, 2, -1, -2)."
            " If the selected move does not require a target (ex: target: self, target: allAdjacent, target: all), choose target: 0"
            f" Player elo is {player_elo}. Player is P2. Opponent elo is {opponent_elo}. Opponent is P1.\n"
        )

        system_prompt = system_prompt + sim.strategy

        state_prompt = (
            battle_prompt
            + opponent_prompt
            + active_pokemon_prompt
            + move_prompt
            + switch_prompt
        )
        state_action_prompt = action_prompt + action_prompt_move + action_prompt_switch

    if return_actions:
        return (
            system_prompt,
            state_prompt,
            action_prompt,
            action_prompt_switch,
            action_prompt_move,
        )
    if return_choices:
        return system_prompt, state_prompt, action_prompt, switch_choices, move_choices

    return system_prompt, state_prompt, state_action_prompt
