"""Bounded-memory (L4/L5) context layer for the LangChain Pokémon agent.

Reimplements AgenticSTS's bounded typed-memory design principles
(``u_d = π(L1..L5)``) in stdlib Python 3.10 — no AgenticSTS code is
ported. Gameplay only reads an immutable L4/L5 snapshot and appends public
telemetry through ``BattleMemoryService`` (or uses no service in off mode).
The separate :mod:`pokechamp.memory.evolution` package is the only component
that may publish post-battle child snapshots.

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
    EPISODE_MIN_RELEVANCE,
    GUIDE_CONFIDENCE_THRESHOLD,
    L4_MAX_ITEMS,
    L5_MAX_ITEMS,
    MEMORY_TOTAL_TOKEN_CEILING,
    MEMORY_FORMAT,
    MemoryLayers,
    PREVIEW_PUBLIC_INFO_MASK,
    SCHEMA_VERSION,
)
from .keys import (
    action_to_id,
    classify_decision_type,
    field_state_key,
    hp_bucket,
    json_source_action_id,
    matchup_key,
    multi_species_key,
    normalize_action_target,
    normalize_species,
    opponent_team_key,
    preview_matchup_key,
    preview_response_supports_order,
    turn_bucket,
)
from .models import (
    BattleEpisode,
    BattleEpisodeV2,
    BattleMemoryContext,
    BattleMemorySnapshot,
    BattleResult,
    DecisionTelemetry,
    DecisionSegment,
    LegalAction,
    MatchupGuide,
    Provenance,
    Skill,
    SkillGateResult,
    SkillTrigger,
    SkillV2,
    WorkingContext,
)
from .public_info import (
    OracleLeakError,
    PUBLIC_BATTLE_FIELDS,
    FORBIDDEN_BATTLE_FIELDS,
    PublicInfoMask,
    PREVIEW_OPPONENT_DESCRIPTOR_FIELDS,
    PREVIEW_OWN_DESCRIPTOR_FIELDS,
    assert_no_oracle_fields,
    pokemon_full_info,
    sanitize_opponent_pokemon,
    sanitize_preview_opponent_pokemon,
    sanitize_preview_own_pokemon,
    validate_preview_descriptor,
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
    build_preview_memory_snapshot,
    build_provenance,
    open_read_only_memory_service,
)
from .stores import (
    EpisodeStore,
    GuideStore,
    ReadOnlyError,
    StoreHashMismatchError,
    StoreMutationError,
    StoreSchemaError,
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
    "EPISODE_MIN_RELEVANCE",
    "SCHEMA_VERSION",
    "MEMORY_FORMAT",
    "MemoryLayers",
    "PREVIEW_PUBLIC_INFO_MASK",
    # models
    "Provenance",
    "BattleMemorySnapshot",
    "LegalAction",
    "BattleMemoryContext",
    "BattleEpisode",
    "BattleEpisodeV2",
    "DecisionSegment",
    "MatchupGuide",
    "Skill",
    "SkillV2",
    "SkillGateResult",
    "SkillTrigger",
    "WorkingContext",
    "DecisionTelemetry",
    "BattleResult",
    # public info
    "PublicInfoMask",
    "PUBLIC_BATTLE_FIELDS",
    "FORBIDDEN_BATTLE_FIELDS",
    "OracleLeakError",
    "PREVIEW_OWN_DESCRIPTOR_FIELDS",
    "PREVIEW_OPPONENT_DESCRIPTOR_FIELDS",
    "sanitize_opponent_pokemon",
    "sanitize_preview_own_pokemon",
    "sanitize_preview_opponent_pokemon",
    "validate_preview_descriptor",
    "pokemon_full_info",
    "assert_no_oracle_fields",
    # keys
    "classify_decision_type",
    "matchup_key",
    "preview_matchup_key",
    "action_to_id",
    "json_source_action_id",
    "preview_response_supports_order",
    "normalize_action_target",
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
    "StoreSchemaError",
    "StoreHashMismatchError",
    "StoreMutationError",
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
    "build_preview_memory_snapshot",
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
