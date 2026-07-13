from types import SimpleNamespace

from pokechamp.langchain_player import LangChainPlayer
from scripts.battles._experiment_observability import (
    fixed_team_integrity,
    packed_team_fingerprint,
    terminal_outcome,
)


class _Builder:
    def __init__(self, packed):
        self.packed = packed

    def yield_team(self):
        return self.packed


def _player(packed):
    return SimpleNamespace(_team=_Builder(packed))


def test_terminal_outcome_keeps_tie_distinct_from_loss():
    assert terminal_outcome(None) == "missing"
    assert terminal_outcome(SimpleNamespace(finished=False, won=None)) == "unresolved"
    assert terminal_outcome(SimpleNamespace(finished=True, won=True)) == "win"
    assert terminal_outcome(SimpleNamespace(finished=True, won=False)) == "loss"
    assert terminal_outcome(SimpleNamespace(finished=True, won=None)) == "tie"


def test_fixed_team_integrity_requires_exact_packed_teams_and_no_rejection():
    result = fixed_team_integrity(
        _player("player-team"),
        _player("opponent-team"),
        "player-team",
        "opponent-team",
        player_rejections=0,
        opponent_rejections=0,
    )
    assert result["team_integrity_verified"] is True
    assert result["actual_player_team_fingerprint"] == packed_team_fingerprint(
        "player-team"
    )

    fallback = fixed_team_integrity(
        _player("fallback"),
        _player("opponent-team"),
        "player-team",
        "opponent-team",
        player_rejections=1,
        opponent_rejections=0,
    )
    assert fallback["team_integrity_verified"] is False


def test_preview_status_is_recorded_even_without_log_directory():
    player = SimpleNamespace(_preview_status_by_battle={}, log_dir=None)
    battle = SimpleNamespace(battle_tag="battle-1")

    LangChainPlayer._log_preview(player, battle, status="parse_fail_fallback")

    assert player._preview_status_by_battle == {"battle-1": "parse_fail_fallback"}
