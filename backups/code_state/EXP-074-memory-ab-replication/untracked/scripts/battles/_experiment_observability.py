"""Pure helpers for auditable fixed-team experiment result rows.

These helpers do not affect battle decisions.  They convert already-existing
runner/player state into explicit outcome, team-integrity, and provenance
fields so a paired analyzer can reject ties, team fallback, or ambiguous runs
instead of silently treating them as losses or intended teams.
"""

from __future__ import annotations

import hashlib
from typing import Any, Optional


def packed_team_fingerprint(packed_team: Optional[str]) -> Optional[str]:
    """Return a stable SHA-256 fingerprint for a packed Showdown team."""
    if not packed_team:
        return None
    return "sha256:" + hashlib.sha256(packed_team.encode("utf-8")).hexdigest()


def current_player_team_fingerprint(player: Any) -> Optional[str]:
    """Fingerprint the team builder currently held by a fixed-team player."""
    builder = getattr(player, "_team", None)
    yield_team = getattr(builder, "yield_team", None)
    if not callable(yield_team):
        return None
    try:
        return packed_team_fingerprint(yield_team())
    except Exception:
        return None


def terminal_outcome(battle: Any) -> str:
    """Classify a finished battle without collapsing ties into losses."""
    if battle is None:
        return "missing"
    if getattr(battle, "finished", False) is not True:
        return "unresolved"
    won = getattr(battle, "won", None)
    if won is True:
        return "win"
    if won is False:
        return "loss"
    return "tie"


def fixed_team_integrity(
    player: Any,
    opponent: Any,
    expected_player_team: str,
    expected_opponent_team: str,
    *,
    player_rejections: int,
    opponent_rejections: int,
) -> dict[str, Any]:
    """Compare the post-battle builders with the exact intended packed teams."""
    expected_player = packed_team_fingerprint(expected_player_team)
    expected_opponent = packed_team_fingerprint(expected_opponent_team)
    actual_player = current_player_team_fingerprint(player)
    actual_opponent = current_player_team_fingerprint(opponent)
    verified = (
        player_rejections == 0
        and opponent_rejections == 0
        and actual_player is not None
        and actual_opponent is not None
        and actual_player == expected_player
        and actual_opponent == expected_opponent
    )
    return {
        "expected_player_team_fingerprint": expected_player,
        "actual_player_team_fingerprint": actual_player,
        "expected_opponent_team_fingerprint": expected_opponent,
        "actual_opponent_team_fingerprint": actual_opponent,
        "player_team_rejections": int(player_rejections),
        "opponent_team_rejections": int(opponent_rejections),
        "team_integrity_verified": bool(verified),
    }


__all__ = [
    "packed_team_fingerprint",
    "current_player_team_fingerprint",
    "terminal_outcome",
    "fixed_team_integrity",
]
