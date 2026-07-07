"""Static configuration constants for the bounded-memory layer.

Phase A (read-only) keeps these as module-level constants — no environment
variables, no runtime overrides — so retrieval is deterministic and
experiments are reproducible. Token budgets adapt AgenticSTS
``config.py`` (combat 300 / route 250 / deck 300 / event 450 / rest 150,
ceiling 600) to Pokémon decision types.
"""

from __future__ import annotations

# Overall token ceiling for the assembled memory context (AgenticSTS default).
MEMORY_TOTAL_TOKEN_CEILING: int = 600

# Per-decision-type token budget (estimated tokens via ``len(text) // 4``).
# Pokémon collapses AgenticSTS's route/deck/event types into four decision
# types; ``lead`` gets a full budget because team-preview is strategic.
DECISION_TOKEN_BUDGETS: dict[str, int] = {
    "normal_move": 300,
    "forced_switch": 250,
    "pivot_reselect": 300,
    "lead": 300,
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

# Recency half-life in hours for episode scoring (AgenticSTS default 72h).
EPISODE_RECENCY_HALF_LIFE_HOURS: float = 72.0

# Schema provenance.
SCHEMA_VERSION: int = 1
MEMORY_FORMAT: str = "pokechamp-memory-v1"

# Default public-info mask recorded on every memory record.
PUBLIC_INFO_MASK_DEFAULT: str = (
    "active,team,opp_revealed,weather,fields,side_conditions," "turn,legal_actions"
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
