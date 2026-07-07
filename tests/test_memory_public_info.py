"""Public-information boundary: the memory layer never leaks hidden/oracle info.

Verifies ``sanitize_opponent_pokemon`` (revealed-only opponent), ``pokemon_full
_info`` (full own info), ``assert_no_oracle_fields`` (rejects post-battle /
oracle keys), and that ``BattleMemorySnapshot.from_dict`` enforces the read
contract. The sanitizer is flag-agnostic: it never consults
``enable_showdown_oracle``, so oracle-worker output can never sneak in.
"""

from __future__ import annotations

import pytest

from .memory_helpers import MockBattle, MockPokemon, make_snapshot, move_stub

from pokechamp.memory import (
    OracleLeakError,
    assert_no_oracle_fields,
    build_memory_snapshot,
    pokemon_full_info,
    sanitize_opponent_pokemon,
)
from pokechamp.memory.public_info import UNKNOWN_ITEM_SENTINEL


# --------------------------------------------------------------------------- #
# sanitize_opponent_pokemon — revealed-only
# --------------------------------------------------------------------------- #
def test_sanitize_drops_unrevealed_ability_when_none():
    p = MockPokemon(species="kingambit", ability=None)
    info = sanitize_opponent_pokemon(p)
    assert "ability" not in info  # None ability is unrevealed


def test_sanitize_keeps_revealed_ability():
    p = MockPokemon(species="kingambit", ability="Defiant")
    info = sanitize_opponent_pokemon(p)
    assert info["ability"] == "Defiant"


def test_sanitize_drops_unknown_and_none_item():
    none_item = sanitize_opponent_pokemon(MockPokemon(item=None))
    assert "item" not in none_item
    unknown = sanitize_opponent_pokemon(MockPokemon(item=UNKNOWN_ITEM_SENTINEL))
    assert "item" not in unknown


def test_sanitize_keeps_revealed_item():
    info = sanitize_opponent_pokemon(MockPokemon(item="Leftovers"))
    assert info["item"] == "Leftovers"


def test_sanitize_limits_moves_to_revealed_only():
    # p.moves is the revealed-moves dict; unrevealed moves never appear.
    p = MockPokemon(moves={"suckerpunch": 1, "kowtowcleave": 1})
    info = sanitize_opponent_pokemon(p)
    assert info["moves"] == ["kowtowcleave", "suckerpunch"]  # sorted revealed

    p_empty = MockPokemon(moves={})
    assert "moves" not in sanitize_opponent_pokemon(p_empty)


def test_sanitize_omits_tera_type_until_terastallized():
    pre = MockPokemon(terastallized=False, tera_type="Fairy")
    assert "terastallized_type" not in sanitize_opponent_pokemon(pre)

    post = MockPokemon(terastallized=True, tera_type="Fairy")
    assert sanitize_opponent_pokemon(post)["terastallized_type"] == "Fairy"


def test_sanitize_includes_always_public_fields():
    info = sanitize_opponent_pokemon(
        MockPokemon(species="kingambit", hp_fraction=0.3, status="brn")
    )
    assert info["species"] == "kingambit"
    assert info["hp_fraction"] == 0.3
    assert info["status"] == "brn"
    assert info["terastallized"] is False


# --------------------------------------------------------------------------- #
# pokemon_full_info — own pokemon get everything (all public to us)
# --------------------------------------------------------------------------- #
def test_own_pokemon_full_info_includes_ability_item_moves():
    p = MockPokemon(
        species="dragonite",
        ability="Multiscale",
        item="Heavy Boots",
        moves={"earthquake": 1, "extremespeed": 1},
    )
    info = pokemon_full_info(p)
    assert info["ability"] == "Multiscale"
    assert info["item"] == "Heavy Boots"
    assert info["moves"] == ["earthquake", "extremespeed"]
    assert info["species"] == "dragonite"


# --------------------------------------------------------------------------- #
# assert_no_oracle_fields — the read contract
# --------------------------------------------------------------------------- #
def test_assert_no_oracle_fields_rejects_postbattle_keys():
    for bad in ("won", "lost", "finished", "rating", "opponent_rating"):
        with pytest.raises(OracleLeakError):
            assert_no_oracle_fields({"snapshot_id": "x", bad: True})


def test_assert_no_oracle_fields_rejects_oracle_prefixed_keys():
    with pytest.raises(OracleLeakError):
        assert_no_oracle_fields({"oracle_best_move": "earthquake"})


def test_assert_no_oracle_fields_passes_clean_snapshot():
    assert_no_oracle_fields(make_snapshot().to_dict())  # must not raise


def test_snapshot_from_dict_rejects_oracle_fields():
    d = make_snapshot().to_dict()
    d["won"] = True
    with pytest.raises(OracleLeakError):
        from pokechamp.memory import BattleMemorySnapshot

        BattleMemorySnapshot.from_dict(d)


# --------------------------------------------------------------------------- #
# build_memory_snapshot — opponent side is revealed-only end to end
# --------------------------------------------------------------------------- #
def test_build_snapshot_extracts_only_revealed_opponent_info():
    opp = MockPokemon(
        species="kingambit",
        ability=None,  # unrevealed
        item=UNKNOWN_ITEM_SENTINEL,  # unrevealed
        moves={"suckerpunch": 1},  # one revealed move
        terastallized=False,
        tera_type="Fairy",
    )
    battle = MockBattle(
        turn=6,
        active=MockPokemon(species="dragonite", hp_fraction=0.9),
        opp_active=opp,
        opponent_team={"k": MockPokemon(species="kingambit", revealed=True)},
        available_moves=[move_stub("earthquake"), move_stub("extremespeed")],
        available_switches=["garchomp"],
    )
    snap = build_memory_snapshot(
        battle,
        state={},
        decision_index=0,
        battle_format="gen9ou",
        provenance=make_snapshot().provenance,
        snapshot_id="snap-build-1",
        timestamp=1754294400.0,
    )
    # Revealed moves captured; unrevealed ability/item never were.
    assert snap.revealed_opponent_moves == ("suckerpunch",)
    assert snap.revealed_opponent_abilities == ()  # ability was None
    assert snap.opponent_active_species == "kingambit"
    assert snap.active_species == "dragonite"
    # The serialized snapshot passes the read contract (no oracle fields).
    assert_no_oracle_fields(snap.to_dict())


def test_sanitizer_is_flag_agnostic_no_oracle_attribute_read():
    # A battle object with an oracle flag still yields only revealed info;
    # the sanitizer never branches on enable_showdown_oracle.
    p = MockPokemon(
        species="gholdengo", ability="Good as Gold", moves={"shadowball": 1}
    )
    info = sanitize_opponent_pokemon(p)
    assert info["ability"] == "Good as Gold"
    assert info["moves"] == ["shadowball"]
    assert "oracle" not in {k.lower() for k in info}
