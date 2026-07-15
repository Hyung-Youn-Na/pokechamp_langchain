"""Static configuration constants for the bounded-memory layer.

These are module-level constants — no environment variables or runtime
overrides — so frozen retrieval is deterministic and experiments are
reproducible. Token budgets adapt AgenticSTS
``config.py`` (combat 300 / route 250 / deck 300 / event 450 / rest 150,
ceiling 600) to Pokémon decision types.
"""

from __future__ import annotations

from enum import Enum


class MemoryLayers(str, Enum):
    """Which long-term layers may be retrieved for a decision."""

    NONE = "none"
    L4 = "l4"
    L5 = "l5"
    BOTH = "both"

    @property
    def includes_l4(self) -> bool:
        return self in (MemoryLayers.L4, MemoryLayers.BOTH)

    @property
    def includes_l5(self) -> bool:
        return self in (MemoryLayers.L5, MemoryLayers.BOTH)

    @classmethod
    def parse(cls, value: "MemoryLayers | str") -> "MemoryLayers":
        return value if isinstance(value, cls) else cls(str(value).lower())


# Overall token ceiling for the assembled memory context (AgenticSTS default).
MEMORY_TOTAL_TOKEN_CEILING: int = 600

# Per-decision-type token budget (estimated tokens via ``len(text) // 4``).
# Team preview is a first-class strategic decision.  It receives the same
# bounded context budget as a normal move while retaining the global ceiling.
DECISION_TOKEN_BUDGETS: dict[str, int] = {
    "lead": 300,
    "normal_move": 300,
    "forced_switch": 250,
    "pivot_reselect": 300,
    "other": 150,
}

# Retrieval caps (AgenticSTS: L4 max 3, L5 max 3).
L4_MAX_ITEMS: int = 3
L5_MAX_ITEMS: int = 3

# Guides with confidence below this are not injected (AgenticSTS default 0.3).
GUIDE_CONFIDENCE_THRESHOLD: float = 0.3

# Score bonus for skills that have never been used (encourages exploration).
SKILL_EXPLORATION_BONUS: float = 5.0

# Token estimator: ~4 characters per token (AgenticSTS heuristic).
TOKEN_CHARS_PER_TOKEN: int = 4

# Recency is deliberately expressed in *experience indices*, never wall-clock
# time.  A lineage therefore retrieves the same context when it is replayed at
# a different date/time.  Thirty experiences corresponds to one complete
# training lineage in the first promotion pilot.
EPISODE_RECENCY_HALF_LIFE_EXPERIENCES: float = 30.0

# An episode must clear this relevance gate before recency/importance scoring.
# This prevents an astronomically small, but non-zero, score from being counted
# as an L4 hit (the v1 seed did this for year-old records).
EPISODE_MIN_RELEVANCE: float = 0.5

# Schema provenance.
SCHEMA_VERSION: int = 2
MEMORY_FORMAT: str = "pokechamp-memory-v2"

# Default public-info mask recorded on every memory record.
PUBLIC_INFO_MASK_DEFAULT: str = (
    "active,team,opp_revealed,weather,terrain,own_hazards,opponent_hazards,"
    "turn,legal_actions,tera_state,plan_state"
)

# Team-preview retrieval deliberately uses a narrower contract than an
# in-battle decision.  Our known set descriptors are safe to show to our own
# player; the opponent descriptor is dex-derived only (never exact
# item/moves/ability/Tera).
PREVIEW_PUBLIC_INFO_MASK: str = (
    "preview_own_team_known,preview_opponent_dex,legal_leads,turn"
)

# Trim priority for ``trim_working_context`` — lowest priority listed FIRST
# (trimmed first when over budget). Skills (L5) are the highest-value signal
# and survive longest; episode exemplars are trimmed first. Mirrors the
# AgenticSTS priority philosophy (event/card memory kept highest).
L4_TRIM_PRIORITY_LOWEST_FIRST: tuple[str, ...] = (
    "episode_hints",
    "short_term_hints",
    "matchup_guide_hints",
    "skill_hints",
)
