"""Bounded-memory (L4/L5) context layer for the LangChain Pokémon agent.

Phase A, read-only. Reimplements AgenticSTS's bounded typed-memory design
principles (``u_d = π(L1..L5)``) in stdlib Python 3.10 — no AgenticSTS code
is ported. The single integration point is ``BattleMemoryService`` (or
``NullBattleMemoryService`` for off mode), called by ``LangChainPlayer``.

Public API:
    MemoryMode, BattleMemoryService, NullBattleMemoryService,
    BattleMemoryServiceProtocol, open_read_only_memory_service,
    build_provenance, build_memory_snapshot,
    BattleMemorySnapshot, BattleMemoryContext, BattleEpisode, MatchupGuide,
    Skill, SkillTrigger, WorkingContext, DecisionTelemetry, BattleResult,
    Provenance,
    EpisodeStore, GuideStore, SkillStore, TelemetryStore, compute_store_hash,
    sanitize_opponent_pokemon, assert_no_oracle_fields, OracleLeakError,
    classify_decision_type, matchup_key, opponent_team_key,
    estimate_tokens, truncate_on_boundary, query_for_decision,
    render_memory_context,
"""

from __future__ import annotations

from .composer import format_working_context, render_memory_context
from .config import (
    DECISION_TOKEN_BUDGETS,
    GUIDE_CONFIDENCE_THRESHOLD,
    L4_MAX_ITEMS,
    L5_MAX_ITEMS,
    MEMORY_TOTAL_TOKEN_CEILING,
    SCHEMA_VERSION,
)
from .keys import (
    classify_decision_type,
    field_state_key,
    hp_bucket,
    matchup_key,
    multi_species_key,
    normalize_species,
    opponent_team_key,
    turn_bucket,
)
from .models import (
    BattleEpisode,
    BattleMemoryContext,
    BattleMemorySnapshot,
    BattleResult,
    DecisionTelemetry,
    MatchupGuide,
    Provenance,
    Skill,
    SkillTrigger,
    WorkingContext,
)
from .public_info import (
    OracleLeakError,
    PUBLIC_BATTLE_FIELDS,
    FORBIDDEN_BATTLE_FIELDS,
    PublicInfoMask,
    assert_no_oracle_fields,
    pokemon_full_info,
    sanitize_opponent_pokemon,
)
from .retriever import (
    decision_type_to_category,
    estimate_tokens,
    query_for_decision,
    trim_hints,
    trim_working_context,
    truncate_on_boundary,
)
from .service import (
    BattleMemoryService,
    BattleMemoryServiceProtocol,
    MemoryMode,
    NullBattleMemoryService,
    build_memory_snapshot,
    build_provenance,
    open_read_only_memory_service,
)
from .stores import (
    EpisodeStore,
    GuideStore,
    ReadOnlyError,
    SkillStore,
    TelemetryStore,
    compute_store_hash,
)
from .validation import (
    EXTRACTOR_VERSION,
    assert_episode_compatible,
    assert_episode_no_oracle_fields,
    assert_snapshot_no_oracle,
    episode_hash,
)
from .corpus import (
    CandidateStore,
    EvalManifest,
    is_eval_battle,
    load_eval_pairings,
)
from .extractor import (
    ExtractionResult,
    RunArtifacts,
    build_episode,
    build_episode_provenance,
    extract_run,
    find_run_json,
    join_battles_to_tags,
    load_run_artifacts,
)

__all__ = [
    # config
    "MEMORY_TOTAL_TOKEN_CEILING",
    "DECISION_TOKEN_BUDGETS",
    "L4_MAX_ITEMS",
    "L5_MAX_ITEMS",
    "GUIDE_CONFIDENCE_THRESHOLD",
    "SCHEMA_VERSION",
    # models
    "Provenance",
    "BattleMemorySnapshot",
    "BattleMemoryContext",
    "BattleEpisode",
    "MatchupGuide",
    "Skill",
    "SkillTrigger",
    "WorkingContext",
    "DecisionTelemetry",
    "BattleResult",
    # public info
    "PublicInfoMask",
    "PUBLIC_BATTLE_FIELDS",
    "FORBIDDEN_BATTLE_FIELDS",
    "OracleLeakError",
    "sanitize_opponent_pokemon",
    "pokemon_full_info",
    "assert_no_oracle_fields",
    # keys
    "classify_decision_type",
    "matchup_key",
    "opponent_team_key",
    "multi_species_key",
    "normalize_species",
    "turn_bucket",
    "hp_bucket",
    "field_state_key",
    # stores
    "EpisodeStore",
    "GuideStore",
    "SkillStore",
    "TelemetryStore",
    "ReadOnlyError",
    "compute_store_hash",
    # retriever
    "estimate_tokens",
    "truncate_on_boundary",
    "trim_hints",
    "trim_working_context",
    "query_for_decision",
    "decision_type_to_category",
    # composer
    "format_working_context",
    "render_memory_context",
    # service
    "MemoryMode",
    "BattleMemoryServiceProtocol",
    "BattleMemoryService",
    "NullBattleMemoryService",
    "open_read_only_memory_service",
    "build_provenance",
    "build_memory_snapshot",
    # validation (Phase B)
    "EXTRACTOR_VERSION",
    "assert_snapshot_no_oracle",
    "assert_episode_no_oracle_fields",
    "assert_episode_compatible",
    "episode_hash",
    # corpus (Phase B)
    "EvalManifest",
    "load_eval_pairings",
    "is_eval_battle",
    "CandidateStore",
    # extractor (Phase B)
    "RunArtifacts",
    "ExtractionResult",
    "find_run_json",
    "load_run_artifacts",
    "join_battles_to_tags",
    "build_episode_provenance",
    "build_episode",
    "extract_run",
]
