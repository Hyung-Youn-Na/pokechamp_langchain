"""Battle agent state schema for LangGraph graphs.

Defines ``BattleAgentState`` — the TypedDict shared by all battle agent
graphs.  Each field represents a slice of the battle state that one or
more graph nodes may read or write.
"""

from __future__ import annotations

from typing import Annotated, Any, Dict, List, Optional

from langchain_core.messages import AnyMessage
from langgraph.graph import add_messages
from typing import TypedDict


def _add_int(a: int, b: int) -> int:
    """Reducer that sums integer values across graph nodes."""
    return a + b


class BattleAgentState(TypedDict):
    """State schema shared by all battle agent graphs.

    Populated once per ``choose_move()`` call from the ``AbstractBattle``
    and ``LocalSim`` objects, then passed through the graph nodes.
    """

    # -- LangChain message channel --
    messages: Annotated[list[AnyMessage], add_messages]

    # -- Battle context (set once per turn) --
    battle_tag: str
    turn: int
    battle_format: str

    # -- Available actions --
    available_moves: List[Dict[str, Any]]
    available_switches: List[Dict[str, Any]]
    can_dynamax: bool
    can_tera: bool

    # -- Battle state summary --
    active_pokemon: Optional[Dict[str, Any]]
    opponent_pokemon: Optional[Dict[str, Any]]
    team_summary: str
    opponent_summary: str
    weather: Optional[str]
    terrain: Optional[str]

    # -- Prompts from state_translate --
    system_prompt: str
    state_prompt: str
    state_action_prompt: str
    constraint_prompt: str

    # -- Reasoning state --
    reasoning: str
    evaluation_scores: Dict[str, float]

    # -- Battle memory (EXP-049a, design D) --
    # Observation-driven (set once per turn from BattleMemory):
    opp_role_balance: Dict[str, int]
    opp_team_roles: Dict[str, List[Dict[str, Any]]]
    opp_revealed: Dict[str, Dict[str, Any]]
    # LLM-driven (written from agent JSON output, read next turn):
    opp_win_condition: str
    my_plan: str
    plan_turn: int
    # Plan resilience nudge (EXP-051): set one turn when the own active mon
    # changed (KO/forced switch); read by _format_memory_brief.
    plan_invalidated: bool
    replan_reason: str
    # Plan reconcile (EXP-060 feedback B2): the plan_reconcile node judges
    # whether my_plan still holds each turn. plan_status in {"keep","revise",
    # "abandon"}; plan_revision_reason carries the one-sentence why;
    # plan_version increments on each revision (0 = teampreview seed);
    # plan_reconcile_signals lists the deterministic signals that triggered
    # the LLM judge (empty → judge skipped, keep).
    plan_status: str
    plan_revision_reason: str
    plan_version: int
    plan_reconcile_signals: List[str]

    # -- Tool call tracking (accumulated via reducer) --
    tool_call_count: Annotated[int, _add_int]

    # -- LLM usage tracking (accumulated via reducer) --
    total_prompt_tokens: Annotated[int, _add_int]
    total_completion_tokens: Annotated[int, _add_int]
    llm_call_count: Annotated[int, _add_int]

    # -- Final output --
    chosen_action: Optional[Dict[str, Any]]
    chosen_dynamax: bool
    chosen_tera: bool
    action_source_response: str
    action_parse_mode: str

    # -- Memory context (set once per decision, before invoke) --
    # Plain (no reducer): written once by the player, last-write-wins.
    memory_context: str
    memory_telemetry: Dict[str, Any]
    decision_index: int
