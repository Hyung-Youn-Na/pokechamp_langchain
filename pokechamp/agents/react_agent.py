"""ReAct battle agent using LangGraph with tool calling.

This is the highest-value new agent: the LLM can call battle analysis
tools (damage calculator, type effectiveness, matchup analysis, etc.)
to gather quantitative data before making a decision.

Graph structure::

    build_context → agent_loop ⇄ tool_execution → parse_action

The agent loop continues until the LLM produces a final answer (no
tool calls) or the maximum number of tool calls is reached.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Mapping, Optional, Sequence

from langchain_core.callbacks.manager import dispatch_custom_event
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.graph import END, StateGraph
from langgraph.graph.state import CompiledStateGraph

from pokechamp.agents.state import BattleAgentState
from pokechamp.agents.llm_logging import (
    TOOL_RESOLUTION_EVENT_NAME,
    TelemetryWriteError,
)
from pokechamp.battle_tools import ALL_BATTLE_TOOLS

# Default maximum tool calls per turn to enforce time limits
DEFAULT_MAX_TOOL_CALLS = 5


def _dispatch_tool_resolution(
    tool_call: Mapping[str, Any],
    *,
    result: str,
    disposition: str,
    counts_toward_budget: bool,
) -> None:
    """Emit one canonical resolution for every model-proposed tool call."""

    dispatch_custom_event(
        TOOL_RESOLUTION_EVENT_NAME,
        {
            "tool_call_id": tool_call.get("id"),
            "tool_name": tool_call.get("name"),
            "tool_args": tool_call.get("args"),
            "tool_result": result,
            "disposition": disposition,
            "counts_toward_budget": counts_toward_budget,
        },
    )


def _resolve_terminal_tool_calls(
    response: AIMessage,
    *,
    max_tool_calls: int,
    source: str,
) -> None:
    """Resolve tool calls from an LLM response routed past execution.

    A zero-budget ``tool_agent`` response, ``plan_reconcile``, and every
    ``strategy_synthesis`` response route directly toward the final decision
    instead of through ``tool_execution``.  Providers can nevertheless emit
    structured tool calls in any of these phases.  They must not be executed
    or injected as ``ToolMessage`` objects, but every proposal still needs a
    canonical resolution for the audit join.
    """

    for tool_call in response.tool_calls:
        content = (
            f"Tool call skipped — {source} has no tool-execution budget. "
            f"The analysis loop has a per-turn cap of {max_tool_calls}. "
            "No tool was executed; the response continues unchanged to the "
            "terminal decision."
        )
        _dispatch_tool_resolution(
            tool_call,
            result=content,
            disposition="budget_exceeded",
            counts_toward_budget=False,
        )


# ---------------------------------------------------------------------------
# System prompt for the ReAct agent
# ---------------------------------------------------------------------------

REACT_SYSTEM_PROMPT = """You are a competitive Pokémon battle AI. Your job is to choose the best move or switch for the current turn.

## Available Tools

You have access to battle analysis tools that provide quantitative data:
- `calculate_damage(move_name, target_species?, source_species?, attacker_side="player"|"opponent")`: Estimate directional damage for a DAMAGING move. It defaults to your active Pokemon attacking the opponent active. For incoming damage, you MUST set `attacker_side="opponent"`; source/target then resolve on the opponent/player sides respectively. Predicted but unrevealed opponent moves are labeled advisory. Pass `source_species` for a bench scenario — see "When to Switch" before acting on it.
- `check_type_effectiveness(attacking_type, defender_species?)`: Check type matchups (e.g. "water" vs "rock" → 2x).
- `analyze_matchup()`: Compare your active Pokemon vs opponent — speed, type advantages, best move.
- `get_team_analysis(side)`: Analyze team weaknesses/resistances. Use side="player" or "opponent".
- `predict_opponent_moves(species?)`: Predict opponent's moveset. Defaults to active opponent.
- `simulate_turn(player_move, estimated_opponent_move)`: Simulate a turn with specific moves. Player-move damage accounts for dynamic move types via the Showdown engine when enabled.
- `get_move_details(move_name)`: Get detailed move info including dynamic properties.
- `evaluate_position()`: Evaluate current battle position score (0-100).
- `get_strategy_insight(species, aspect?)`: Get Smogon community strategy (role / what it checks / weaknesses / win paths) for a Pokemon species. Use it to understand a species' long-term strategic role.

## Decision Process

1. Read the battle state carefully — note your available moves and switches
2. Use `calculate_damage` on your available moves (active, and bench candidates when weighing a switch)
3. When survival matters, calculate the opponent's likely incoming move with `attacker_side="opponent"`
4. Compare damage results and choose the best action
5. Output your final JSON decision
5b. If considering a switch (not a pivot move), weigh the switch cost (lost turn + entry-hazard damage) against the gain — use `source_species` to get the bench Pokemon's damage, then decide if the gain clears the cost bar (see "When to Switch").

## When to Switch

**Switching costs a full turn**: the opponent gets a free move, and your incoming Pokemon takes entry-hazard damage (Stealth Rock / Spikes / Toxic Spikes) on entry. Switch ONLY when one holds:
1. Your active will be **KO'd next turn** and cannot KO the opponent first.
2. Your active is **fully walled** (all its moves 0x or heavily resisted, no progress possible).
3. The opponent is **boosting / setting up** and threatens a sweep you cannot stop with the active.

Do NOT switch merely because a bench Pokemon's raw damage on one move is higher — the tempo loss + hazard damage usually outweighs a single-move damage edge. Prefer a **pivot move** (U-turn / Volt Switch / Flip Turn) when you want to switch without losing tempo. To compare a switch-in candidate's damage against the opponent, call `calculate_damage(move_name, source_species=<bench pokemon>)` — its result carries a `switch_cost_note` reminding you of the cost.

## CRITICAL Rules

- You may call at most **{max_tools} tools** per turn. Plan your tool usage efficiently.
- **Only calculate damage for moves a Pokemon actually has** — listed in the prompt for the active Pokemon, and in each bench Pokemon's "Moves:" list. To estimate a SWITCH-IN candidate's move damage, pass `source_species=<that bench pokemon>` (then heed the `switch_cost_note`). Do NOT request damage for moves not in any listed moveset.
- For an opponent attack, call for example `calculate_damage(move_name="gunkshot", attacker_side="opponent", source_species="arbok", target_species="slowkinggalar")`. Omitting `attacker_side="opponent"` means the PLAYER is attacking and will never be interpreted as an incoming hit.
- Opponent moves must be revealed or returned by `predict_opponent_moves`. Treat a `predicted_opponent_move` result as a plausible risk scenario, not proof that the opponent has that move.
- Do NOT call `calculate_damage` for status moves like Protect, Recover, Toxic, etc.
- If a tool returns an error, do NOT retry the same call — move on to a different tool or make your decision.
- When you have enough data, stop calling tools and output your JSON decision.

## Output Format (MANDATORY)

Your final response MUST be ONLY a JSON object. No prose before or after.
DO NOT wrap in markdown code fences.

CORRECT: {{"move": "earthquake"}}
CORRECT: {{"switch": "toxapex"}}
WRONG: Based on my analysis, the best move is {{"move": "earthquake"}}
WRONG: I think Earthquake is the best because...

JSON keys:
- To use a move: {{"move": "<move_name>"}}
- To switch: {{"switch": "<pokemon_species>"}}
- To use Dynamax: {{"dynamax": "<move_name>"}}
- To Terastallize: {{"terastallize": "<move_name>"}}
- Optional, for long-term consistency: {{"win_condition_opponent": "<brief>"}} and {{"my_plan": "<your win path + next step>"}}. These carry to future turns (see the "Battle Memory" section in the state); update them when your read of the game changes.
"""


# ---------------------------------------------------------------------------
# Memory brief rendering (design D, EXP-049a)
# ---------------------------------------------------------------------------


def _format_memory_brief(state: BattleAgentState) -> str:
    """Render a compact memory brief from state for the user prompt.

    Surfaces the battle-scoped memory slices so the agent stays consistent
    with its long-term read of the game instead of optimising one turn in
    isolation. Returns "" when no memory is available (early turns).
    """
    parts: list[str] = []

    role_balance = state.get("opp_role_balance") or {}
    if role_balance:
        items = sorted(role_balance.items(), key=lambda kv: -kv[1])
        parts.append(
            "Opponent team roles: " + ", ".join(f"{cat} x{n}" for cat, n in items)
        )

    revealed = state.get("opp_revealed") or {}
    rev_lines: list[str] = []
    for species, info in revealed.items():
        bits: list[str] = []
        moves = info.get("moves") or []
        if moves:
            bits.append("moves: " + ", ".join(moves))
        if info.get("item"):
            bits.append(f"item: {info['item']}")
        if info.get("tera"):
            bits.append(f"tera: {info['tera']}")
        if bits:
            rev_lines.append(f"  - {species} ({'; '.join(bits)})")
    if rev_lines:
        parts.append("Opponent revealed so far:\n" + "\n".join(rev_lines))

    opp_wc = state.get("opp_win_condition") or ""
    if opp_wc:
        parts.append(f"Inferred opponent win condition: {opp_wc}")

    my_plan = state.get("my_plan") or ""
    plan_turn = state.get("plan_turn") or 0
    if my_plan:
        parts.append(f"My current plan (turn {plan_turn}): {my_plan}")

    # EXP-051 plan resilience: one-turn replan nudge when the own active mon
    # changed (KO/forced switch). _format_memory_brief is called by both
    # build_context and strategy_synthesis, so this surfaces in both prompts.
    if state.get("plan_invalidated"):
        parts.append(
            f"⚠️ PLAN DISRUPTED — {state.get('replan_reason', '')}. "
            f"Re-assess your win path; update my_plan only if it genuinely shifted."
        )

    if not parts:
        return ""
    return "\n\n## Battle Memory (accumulated across turns)\n" + "\n".join(parts)


# ---------------------------------------------------------------------------
# System prompt for the strategy synthesis node (EXP-049b, design B)
# ---------------------------------------------------------------------------

STRATEGY_SYSTEM_PROMPT = """You are the STRATEGY SYNTHESISER for a Pokémon battle. The tool-agent has already gathered quantitative data (damage estimates, type effectiveness, turn simulations). Your job is to synthesise that into a strategic decision AND a long-term plan.

## CRITICAL: my_plan is a LONG-TERM win path, NOT this turn's action

my_plan must describe how you win the WHOLE battle, not what you do this turn. The "Battle Memory" section shows your previous my_plan — keep it stable and only change it when your read of the win path genuinely shifts.

If the Battle Memory flags your plan as disrupted (your active Pokemon was KO'd or forced out), re-formulate my_plan only when your long-term win path actually changed — do not rewrite it for one-turn tactical events.

GOOD my_plan examples:
- "Set Stealth Rock with Ting-Lu early, then win by sweeping with Gholdengo once the opponent's special wall (Clodsire) is removed."
- "Opponent's only win condition is Dragonite Dragon Dance; keep Ceruledge (Shadow Sneak priority) alive as the revenge killer and win the long game by chipping."

BAD my_plan (this is just THIS turn's action — do NOT repeat it here):
- "KO Ogerpon with Thunderbolt this turn."
- "Switch to Jolteon."

Use the tool results and battle state to decide THIS turn's action (move/switch), but write my_plan as the multi-turn win path. win_condition_opponent is the opponent's analogous long-term path.

## Output (JSON only, no prose, no code fences)

{{"move": "<move_name>"}}  OR  {{"switch": "<species>"}}
plus (when your read changes):
{{"win_condition_opponent": "<their long-term win path>", "my_plan": "<your long-term win path>"}}
"""


# ---------------------------------------------------------------------------
# Plan reconcile (EXP-060 feedback B2): judge whether my_plan still holds
# ---------------------------------------------------------------------------

PLAN_RECONCILE_SYSTEM_PROMPT = """You are the PLAN RECONCILER for a Pokémon battle. You are shown the team's current long-term win plan (my_plan) plus the latest battle observations and a list of signals that *may* contradict it. Decide whether the plan still holds.

You do NOT choose a move or switch. You ONLY judge the plan:
- "keep": the plan's premise still holds against current observations.
- "revise": a specific observation contradicts the premise, but a minimal re-statement of the win path fixes it.
- "abandon": the premise is fundamentally broken and a different win path is needed.

Be CONSERVATIVE — prefer "keep" unless a concrete observation breaks the premise. A one-turn tactical event (a single KO, a chip) is NOT enough to abandon a multi-turn plan. When revising, write the new MINIMAL win path (not this turn's action).

Output ONLY a JSON object, no prose, no code fences:
{{"plan_status": "keep" | "revise" | "abandon", "plan_revision_reason": "<one short sentence>", "revised_my_plan": "<only when revise/abandon>", "confidence": 0.0}}
"""

# Field-condition keywords the plan text may reference, used to detect a
# weather/terrain overwrite that breaks a field-dependent plan. Conservative:
# only a NAMED plan condition vs a DIFFERENT current condition triggers a signal.
_FIELD_CONDITION_TERMS = {
    "rain": ("rain", "swift swim", "rain dish", "hydration", "drizzle"),
    "sun": ("sun", "sunny", "chlorophyll", "solar beam", "solarblade", "drought"),
    "sand": ("sand", "sand rush", "sand force", "sand stream"),
    "snow": ("snow", "slush rush", "ice body", "snow warning"),
}


def detect_plan_reconcile_signals(state: BattleAgentState) -> list:
    """Rule-based pre-check (EXP-060 feedback B2, EXP-063 sensitivity pass).

    Collects plan-invalidation CANDIDATE signals. Returns ``[]`` when nothing
    looks contradictory → the caller skips the LLM judge and returns "keep".

    EXP-062 found the original 3-signal detector never fired in 10 battles
    (plan_reconcile stayed no-op). EXP-063 broadens the triggers so the judge
    actually runs on game-state changes a human would re-plan around: a
    revealed opponent setup move / tera / line-changing item, the planned
    win-con active mon dropping into KO range, weather overwrite, the KO
    nudge, and a stale plan. Still deterministic and state-only.
    """
    signals: list[str] = []
    if state.get("plan_invalidated"):
        signals.append("own_active_changed_ko")

    my_plan = (state.get("my_plan") or "").lower()
    weather = (state.get("weather") or "").lower()

    # weather overwrite: plan names a field condition the current weather is NOT
    if my_plan and weather:
        plan_conds = {
            cond
            for cond, terms in _FIELD_CONDITION_TERMS.items()
            if any(t in my_plan for t in terms)
        }
        current_cond = next(
            (cond for cond in _FIELD_CONDITION_TERMS if cond in weather), None
        )
        if plan_conds and current_cond and current_cond not in plan_conds:
            signals.append("weather_overwritten")

    opp_rev = state.get("opp_revealed") or {}

    # revealing a line-changing item. Only ACTIVE items that reshape the line
    # (immunity / activation / contact penalty / lock) — passive regen orbs
    # (Leftovers/Life Orb) are excluded: they were the EXP-065 smoke
    # over-trigger and the judge always kept them anyway.
    _LINE_ITEMS = (
        "choice",
        "booster",
        "sash",
        "heavy-duty",
        "air balloon",
        "weakness policy",
        "light clay",
        "rocky helmet",
        "protective pads",
        "binding band",
        "throat spray",
    )
    for info in opp_rev.values():
        item = (info.get("item") or "").lower()
        if any(k in item for k in _LINE_ITEMS):
            signals.append("item_reveal_changes_line")
            break

    # opponent revealed a setup / sweeper move — the plan's clock may have moved
    _SETUP_MOVES = (
        "swordsdance",
        "dragondance",
        "nastyplot",
        "quiverdance",
        "calmmind",
        "shellsmash",
        "bellydrum",
        "growth",
        "agility",
        "bulkup",
        "workup",
        "honeclaws",
        "tailglow",
        "shiftgear",
        "filletaway",
    )
    for info in opp_rev.values():
        moves = [m.lower().replace(" ", "") for m in (info.get("moves") or [])]
        if any(m in _SETUP_MOVES for m in moves):
            signals.append("opp_setup_move_reveal")
            break

    # opponent terastallized — a type premiss in the plan may be broken
    for info in opp_rev.values():
        if info.get("tera"):
            signals.append("opp_tera_reveal")
            break

    # own active mon (often the current win-con piece) dropped into KO range
    own = state.get("active_pokemon") or {}
    if isinstance(own, dict) and own.get("hp_fraction") is not None:
        try:
            if float(own["hp_fraction"]) < 0.34:
                signals.append("own_active_low_hp")
        except (TypeError, ValueError):
            pass

    # stale plan — re-judge periodically even without an acute event
    plan_turn = state.get("plan_turn") or 0
    turn = state.get("turn") or 0
    if plan_turn and turn - plan_turn >= 6:
        signals.append("plan_stale")

    return signals


def _render_plan_reconcile_brief(state: BattleAgentState, signals: list) -> str:
    """Compact brief for the plan-reconcile LLM judge."""
    lines = ["Current my_plan:", f"  {state.get('my_plan') or '(none)'}"]
    lines.append(
        f"Inferred opponent win condition: {state.get('opp_win_condition') or '(none)'}"
    )
    lines.append(f"Turn: {state.get('turn', 0)}")
    weather = state.get("weather") or "none"
    terrain = state.get("terrain") or "none"
    lines.append(f"Current weather: {weather}  |  terrain: {terrain}")
    if state.get("plan_invalidated"):
        lines.append(
            f"Plan-disruption nudge: {state.get('replan_reason') or 'active mon changed (KO/forced)'}"
        )
    opp_rev = state.get("opp_revealed") or {}
    if opp_rev:
        rev_bits = []
        for species, info in opp_rev.items():
            moves = ", ".join((info.get("moves") or [])[:4])
            rev_bits.append(
                f"  - {species}: moves[{moves}] item={info.get('item')} tera={info.get('tera')}"
            )
        lines.append("Opponent revealed so far:\n" + "\n".join(rev_bits))
    lines.append(f"Contradiction signals: {', '.join(signals) if signals else 'none'}")
    lines.append(
        "Judge ONLY whether the plan still holds. "
        "Do NOT pick a move/switch. Output the JSON per the system prompt."
    )
    return "\n".join(lines)


def _parse_plan_reconcile(text: str) -> dict:
    """Parse the reconcile JSON. Lenient: defaults to keep on any failure so a
    malformed judge response never breaks the turn."""
    out = {"plan_status": "keep", "plan_revision_reason": "", "revised_my_plan": ""}
    if not text:
        return out
    raw = text.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw[:4].lower() == "json":
            raw = raw[4:]
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return out
    try:
        obj = json.loads(raw[start : end + 1])
    except (json.JSONDecodeError, ValueError):
        return out
    if not isinstance(obj, dict):
        return out
    status = str(obj.get("plan_status") or "keep").lower().strip()
    if status not in ("keep", "revise", "abandon"):
        status = "keep"
    out["plan_status"] = status
    out["plan_revision_reason"] = str(obj.get("plan_revision_reason") or "")[:240]
    revised = obj.get("revised_my_plan")
    if isinstance(revised, str) and revised.strip() and status in ("revise", "abandon"):
        out["revised_my_plan"] = revised.strip()
    return out


def _make_plan_reconcile(max_tool_calls: int):
    """Create a ``plan_reconcile`` node (EXP-060 feedback B2).

    Runs a deterministic signal pre-check; if no contradiction candidate is
    found, returns ``keep`` WITHOUT an LLM call (latency / cost guard). When
    signals exist, asks the LLM to judge keep/revise/abandon and — on
    revise/abandon — surfaces a minimal revised plan that the downstream
    strategy node (and the player's memory-lift) then carry.
    """

    def plan_reconcile(
        state: BattleAgentState,
        *,
        llm: BaseChatModel,
    ) -> dict:
        from pokechamp.agents.common import extract_llm_usage

        my_plan = state.get("my_plan") or ""
        cur_version = state.get("plan_version", 0) or 0
        # Nothing to reconcile (early turns before teampreview seed) → keep.
        if not my_plan:
            return {
                "plan_status": "keep",
                "plan_revision_reason": "",
                "plan_version": cur_version,
                "plan_reconcile_signals": [],
            }

        signals = detect_plan_reconcile_signals(state)
        # No contradiction candidate → keep, skip the LLM judge entirely.
        if not signals:
            return {
                "plan_status": "keep",
                "plan_revision_reason": "",
                "plan_version": cur_version,
                "plan_reconcile_signals": [],
            }

        brief = _render_plan_reconcile_brief(state, signals)
        try:
            json_llm = llm.bind(response_format={"type": "json_object"})
            response = json_llm.invoke(
                [
                    SystemMessage(content=PLAN_RECONCILE_SYSTEM_PROMPT),
                    HumanMessage(content=brief),
                ]
            )
        except TelemetryWriteError:
            raise
        except Exception as e:
            return {
                "plan_status": "keep",
                "plan_revision_reason": f"judge_failed: {str(e)[:80]}",
                "plan_version": cur_version,
                "plan_reconcile_signals": signals,
            }

        _resolve_terminal_tool_calls(
            response,
            max_tool_calls=max_tool_calls,
            source="plan reconciliation",
        )
        verdict = _parse_plan_reconcile(response.content or "")
        result: Dict[str, Any] = {
            "plan_status": verdict["plan_status"],
            "plan_revision_reason": verdict["plan_revision_reason"],
            "plan_reconcile_signals": signals,
        }
        if verdict["revised_my_plan"]:
            # Surface the revised plan so the strategy node + memory-lift see it.
            result["my_plan"] = verdict["revised_my_plan"]
            result["plan_version"] = cur_version + 1
        else:
            result["plan_version"] = cur_version
        result.update(extract_llm_usage(response))
        return result

    return plan_reconcile


# ---------------------------------------------------------------------------
# Graph nodes
# ---------------------------------------------------------------------------


def _make_build_context(max_tool_calls: int):
    """Create a ``build_context`` node bound to a specific tool-call limit."""

    def build_context(state: BattleAgentState) -> dict:
        """Build the initial prompt with battle state context.

        Uses ``state_translate()`` output (same as IO/CoT agents) so that
        all agents see identical battle state — ensuring experiment
        comparability.  The constraint prompt (output format + gimmick
        options) is appended to enforce consistent action parsing.
        """
        system_content = REACT_SYSTEM_PROMPT.format(max_tools=max_tool_calls)

        # Reuse the same battle state text that IO/CoT agents use.
        # memory_context (L4/L5 bounded memory) is prepended so the agent
        # sees retrieved skills/guides/episodes before the live state. When
        # memory is off or retrieval is empty this is "" and the prompt is
        # byte-identical to the no-memory baseline.
        user_content = (
            state.get("memory_context", "")
            + state.get("state_prompt", "")
            + state.get("state_action_prompt", "")
            + state.get("constraint_prompt", "")
        )
        # Inject the battle-scoped memory brief (design D, EXP-049a) so the
        # agent reasons over accumulated roles / revealed info / its own plan.
        memory_brief = _format_memory_brief(state)
        if memory_brief:
            user_content += memory_brief

        messages = [
            SystemMessage(content=system_content),
            HumanMessage(content=user_content),
        ]
        return {"messages": messages}

    return build_context


def _make_tool_agent(max_tool_calls: int):
    """Create a ``tool_agent`` node bound to a specific tool-call limit.

    Responsibilities (EXP-049b, design B): tool calling ONLY. Strategic
    synthesis is delegated to the ``strategy_synthesis`` node, which runs a
    clean rebuild after the tool loop ends — so this node never force-
    terminates or emits a final action.
    """

    def tool_agent(
        state: BattleAgentState,
        *,
        llm: BaseChatModel,
        tools: Sequence[BaseTool],
    ) -> dict:
        """LLM decides which (if any) tools to call."""
        from pokechamp.agents.common import extract_llm_usage

        tool_call_count = state.get("tool_call_count", 0)
        messages = list(state["messages"])

        # Budget hint nudges efficient, well-grounded termination without
        # adding new system instructions (EXP-002~004 prompt-bloat guard).
        remaining = max_tool_calls - tool_call_count
        if tool_call_count >= 2 and remaining <= 2:
            hint = (
                f"[BUDGET: {remaining} call(s) left. Before the next "
                f"tool, ask: will its result change my final decision? "
                f"If not, stop calling tools.]"
            )
        else:
            hint = (
                f"[BUDGET: You have {remaining} tool call(s) "
                f"remaining. Plan accordingly.]"
            )
        messages.append(HumanMessage(content=hint))

        llm_with_tools = llm.bind_tools(tools)
        response = llm_with_tools.invoke(messages)
        if remaining <= 0:
            _resolve_terminal_tool_calls(
                response,
                max_tool_calls=max_tool_calls,
                source="the terminal tool-agent response",
            )

        result: Dict[str, Any] = {"messages": [response]}
        result.update(extract_llm_usage(response))
        return result

    return tool_agent


def _make_strategy_synthesis(max_tool_calls: int):
    """Create a ``strategy_synthesis`` node (EXP-049b, design B).

    Runs a CLEAN rebuild after the tool loop ends (tools exhausted, budget
    reached, or the tool-agent produced no tool calls). It summarises the
    tool results + the tool-agent's reasoning + the battle memory brief,
    then asks the model for a strategic decision + long-term plan.

    The clean rebuild (vs. continuing the accumulated message history)
    avoids the per-turn prompt bloat seen in EXP-049a, and the dedicated
    STRATEGY_SYSTEM_PROMPT forces ``my_plan`` to be a long-term win path
    rather than a restatement of this turn's action (the 95.4% short-term
    restatement failure mode of EXP-049a).
    """

    def strategy_synthesis(
        state: BattleAgentState,
        *,
        llm: BaseChatModel,
    ) -> dict:
        from pokechamp.agents.common import extract_llm_usage, parse_action_json

        # Collect tool results + the tool-agent's last reasoning from the
        # accumulated message history, then discard the history itself.
        tool_results: list[str] = []
        last_ai_reasoning = ""
        for m in state["messages"]:
            if isinstance(m, ToolMessage):
                tool_results.append(m.content)
        for m in reversed(state["messages"]):
            if isinstance(m, AIMessage) and m.content:
                last_ai_reasoning = m.content
                break

        system_content = STRATEGY_SYSTEM_PROMPT
        # memory_context (L4/L5 bounded memory) prepended so the final
        # strategic decision also sees retrieved skills/guides/episodes
        # (off / empty retrieval -> "" -> byte-identical to baseline).
        user_content = (
            state.get("memory_context", "")
            + state.get("state_prompt", "")
            + state.get("state_action_prompt", "")
            + state.get("constraint_prompt", "")
        )
        memory_brief = _format_memory_brief(state)
        if memory_brief:
            user_content += memory_brief
        # EXP-060 feedback B3: surface the plan_reconcile verdict (run just
        # before this node) so strategy knows whether it is following a kept /
        # revised / abandoned plan. memory_brief already carries the (possibly
        # revised) my_plan text; this adds the verdict + reason.
        plan_status = (state.get("plan_status") or "keep").lower()
        if plan_status in ("revise", "abandon"):
            user_content += (
                f"\n\n## Plan Reconcile ({plan_status}): "
                f"{state.get('plan_revision_reason', '')}"
            )
        if tool_results:
            user_content += "\n\n## Tool Results:\n" + "\n".join(
                f"- {r}" for r in tool_results
            )
        if last_ai_reasoning:
            user_content += f"\n\n## Tool-Agent Reasoning:\n{last_ai_reasoning}"

        clean_messages = [
            SystemMessage(content=system_content),
            HumanMessage(content=user_content),
        ]
        json_llm = llm.bind(response_format={"type": "json_object"})
        response = json_llm.invoke(clean_messages)
        _resolve_terminal_tool_calls(
            response,
            max_tool_calls=max_tool_calls,
            source="strategy synthesis",
        )
        completed_responses = [response]

        # Retry once if the response isn't parseable JSON.
        if response.content and parse_action_json(response.content, None) is None:
            retry_messages = [
                SystemMessage(
                    content=system_content
                    + "\n\nIMPORTANT: Output ONLY a raw JSON object, no other text."
                ),
                HumanMessage(
                    content=user_content
                    + "\n\nYour previous answer was not one valid JSON object. "
                    "Re-evaluate this same battle state and return the corrected "
                    "JSON object only."
                ),
            ]
            response = json_llm.invoke(retry_messages)
            _resolve_terminal_tool_calls(
                response,
                max_tool_calls=max_tool_calls,
                source="strategy synthesis",
            )
            completed_responses.append(response)

        result: Dict[str, Any] = {
            "messages": [response],
            "reasoning": response.content or "",
        }
        total_usage = {
            "total_prompt_tokens": 0,
            "total_completion_tokens": 0,
            "llm_call_count": 0,
        }
        for completed in completed_responses:
            usage = extract_llm_usage(completed)
            for field in total_usage:
                total_usage[field] += usage[field]
        result.update(total_usage)
        return result

    return strategy_synthesis


def tool_execution(
    state: BattleAgentState,
    *,
    tools_by_name: Dict[str, BaseTool],
    max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS,
) -> dict:
    """Execute any tool calls from the last AI message.

    Respects the tool-call budget: if the last AIMessage requests more
    tool calls than remaining budget allows, only the first *remaining*
    calls are executed.  Unexecuted calls receive a "budget exceeded"
    ToolMessage so that every ``tool_call_id`` has a matching response.

    Duplicate tool calls (same name + args) are intercepted and return
    a cached-style message instead of re-executing, preventing
    degenerate loops where small models repeat the same query.
    """
    last_message = state["messages"][-1]
    if not isinstance(last_message, AIMessage) or not last_message.tool_calls:
        return {"messages": []}

    tool_call_count = state.get("tool_call_count", 0)
    remaining = max(0, max_tool_calls - tool_call_count)

    # Collect signatures of previously executed tool calls for dedup.
    executed_signatures: set[tuple[str, str]] = set()
    msgs = state["messages"]
    for i, msg in enumerate(msgs):
        if isinstance(msg, AIMessage) and msg.tool_calls:
            for tc in msg.tool_calls:
                tc_id = tc["id"]
                # Check if this tool_call has a matching ToolMessage
                has_response = any(
                    isinstance(m, ToolMessage) and m.tool_call_id == tc_id
                    for m in msgs[i + 1 :]
                )
                if has_response:
                    sig = (tc["name"], json.dumps(tc["args"], sort_keys=True))
                    executed_signatures.add(sig)

    # Truncate to fit remaining budget
    pending = last_message.tool_calls
    calls_to_execute = pending[:remaining]
    calls_to_skip = pending[remaining:]

    tool_messages: list[ToolMessage] = []
    success_count = 0

    for tool_call in calls_to_execute:
        tool_name = tool_call["name"]

        # Dedup: skip tool calls with identical (name, args) signatures
        sig = (tool_name, json.dumps(tool_call["args"], sort_keys=True))
        if sig in executed_signatures:
            content = (
                f"Tool {tool_name} was already called with these "
                f"arguments.  Use a different approach or output "
                f"your final JSON decision."
            )
            tool_messages.append(
                ToolMessage(
                    content=content,
                    tool_call_id=tool_call["id"],
                )
            )
            _dispatch_tool_resolution(
                tool_call,
                result=content,
                disposition="duplicate",
                counts_toward_budget=False,
            )
            continue

        tool_fn = tools_by_name.get(tool_name)

        if tool_fn is None:
            content = f"Error: Tool '{tool_name}' not found."
            tool_messages.append(
                ToolMessage(
                    content=content,
                    tool_call_id=tool_call["id"],
                )
            )
            _dispatch_tool_resolution(
                tool_call,
                result=content,
                disposition="unknown_tool",
                counts_toward_budget=False,
            )
            continue

        try:
            result = tool_fn.invoke(tool_call["args"])
            # Ensure result is a string
            content = result if isinstance(result, str) else str(result)
            tool_messages.append(
                ToolMessage(content=content, tool_call_id=tool_call["id"])
            )
            # no_data 플래그: 유의미하지 않은 도구 결과(get_strategy_insight 빈 overview
            # 등)는 tool-call 예산에서 제외 — LLM이 대안 도구를 부를 예산 확보 (2026-06-25).
            budget_free = False
            try:
                parsed = json.loads(content)
                if isinstance(parsed, dict) and parsed.get("no_data"):
                    budget_free = True
            except (json.JSONDecodeError, TypeError, ValueError):
                pass
            _dispatch_tool_resolution(
                tool_call,
                result=content,
                disposition="no_data" if budget_free else "executed",
                counts_toward_budget=not budget_free,
            )
            if not budget_free:
                success_count += 1
        except Exception as e:
            content = (
                f"Tool {tool_name} could not complete. "
                f"Try a different approach or make your decision now. "
                f"(Detail: {str(e)[:100]})"
            )
            tool_messages.append(
                ToolMessage(
                    content=content,
                    tool_call_id=tool_call["id"],
                )
            )
            _dispatch_tool_resolution(
                tool_call,
                result=content,
                disposition="execution_error",
                counts_toward_budget=False,
            )

    # Generate "budget exceeded" responses for skipped calls so that
    # every tool_call_id has a matching ToolMessage (prevents dangling
    # tool_calls that cause API 400 errors).
    for tool_call in calls_to_skip:
        content = (
            f"Tool call skipped — tool-call budget of "
            f"{max_tool_calls} has been reached. "
            f"Output your final JSON decision now."
        )
        tool_messages.append(
            ToolMessage(
                content=content,
                tool_call_id=tool_call["id"],
            )
        )
        _dispatch_tool_resolution(
            tool_call,
            result=content,
            disposition="budget_exceeded",
            counts_toward_budget=False,
        )

    return {"messages": tool_messages, "tool_call_count": success_count}


def parse_action(state: BattleAgentState) -> dict:
    """Extract the final JSON action from the conversation.

    Falls back to prose extraction when JSON parsing fails, searching
    the last AI message for available move/switch names.

    Handles the force-termination edge case where the LLM may return
    ``tool_calls`` alongside content even when tools were not bound.
    In that scenario we still parse ``content`` for a valid JSON action.
    """
    from pokechamp.agents.common import (
        extract_action_from_prose,
        parse_action_json,
    )

    def _try_parse(msg: AIMessage) -> Optional[Dict[str, Any]]:
        """Attempt JSON then prose extraction on a single AIMessage."""
        content = msg.content
        if not content:
            return None

        # Primary: JSON parse
        action = parse_action_json(content, None)
        if action is not None:
            result: Dict[str, Any] = {
                "chosen_action": action,
                "action_source_response": content,
                "action_parse_mode": "json",
            }
            if action.get("dynamax"):
                result["chosen_dynamax"] = True
            if action.get("tera"):
                result["chosen_tera"] = True
            # Lift strategy-memory keys to the top level so LangGraph writes
            # them to state and the player persists them (design D, EXP-049a).
            if action.get("opp_win_condition"):
                result["opp_win_condition"] = action["opp_win_condition"]
            if action.get("my_plan"):
                result["my_plan"] = action["my_plan"]
            return result

        # Fallback: prose extraction for this message
        move_ids = [m["id"] for m in state.get("available_moves", [])]
        switch_species = [s["species"] for s in state.get("available_switches", [])]
        action = extract_action_from_prose(content, move_ids, switch_species)
        if action is not None:
            result = {
                "chosen_action": action,
                "action_source_response": content,
                "action_parse_mode": "prose",
            }
            if action.get("dynamax"):
                result["chosen_dynamax"] = True
            if action.get("tera"):
                result["chosen_tera"] = True
            return result

        return None

    # Walk messages in reverse — prefer AIMessages without tool_calls,
    # but also try messages WITH tool_calls (force-termination scenario
    # where GLM-5.1 returns tool_calls alongside JSON content).
    for msg in reversed(state["messages"]):
        if isinstance(msg, AIMessage):
            # Fast path: no tool_calls → parse directly
            if not msg.tool_calls:
                parsed = _try_parse(msg)
                if parsed is not None:
                    return parsed
            else:
                # Force-termination fallback: tool_calls present but
                # content may still contain the JSON action we need.
                parsed = _try_parse(msg)
                if parsed is not None:
                    return parsed

    return {
        "chosen_action": None,
        "action_source_response": "",
        "action_parse_mode": "",
    }


# ---------------------------------------------------------------------------
# Routing logic
# ---------------------------------------------------------------------------


def _make_should_continue(max_tool_calls: int):
    """Create a ``should_continue`` router bound to a specific tool-call limit."""

    def should_continue(state: BattleAgentState) -> str:
        """Route after tool_agent: call more tools, or synthesise strategy.

        Tool calls remain + budget available → "tools". Otherwise (no tool
        calls, or budget exhausted) → "strategy_synthesis" for the clean
        rebuild decision (EXP-049b, design B).
        """
        last_message = state["messages"][-1] if state["messages"] else None

        tool_call_count = state.get("tool_call_count", 0)
        if tool_call_count >= max_tool_calls:
            return "strategy_synthesis"

        if isinstance(last_message, AIMessage) and last_message.tool_calls:
            # Budget remaining → execute tools (tool_execution truncates to
            # fit); else synthesise.
            remaining = max_tool_calls - tool_call_count
            if remaining <= 0:
                return "strategy_synthesis"
            return "tools"

        return "strategy_synthesis"

    return should_continue


# ---------------------------------------------------------------------------
# Graph factory
# ---------------------------------------------------------------------------


def create_react_agent(
    llm: BaseChatModel,
    tools: Optional[Sequence[BaseTool]] = None,
    max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS,
    enable_plan_reconcile: bool = True,
) -> CompiledStateGraph:
    """Create a compiled ReAct battle agent graph.

    Args:
        llm: A LangChain ``BaseChatModel`` instance that supports tool
            calling.
        tools: Battle tools to make available.  Defaults to all tools
            from ``battle_tools.ALL_BATTLE_TOOLS``.
        max_tool_calls: Maximum number of tool calls per turn.
            Defaults to ``DEFAULT_MAX_TOOL_CALLS`` (5).
        enable_plan_reconcile: When True (default, EXP-060 feedback B2) insert
            the ``plan_reconcile`` node between the tool loop and
            ``strategy_synthesis``. When False, route the tool loop straight to
            ``strategy_synthesis`` (legacy topology) — used to ablate the
            reconcile lever (C1 vs C2).

    Returns:
        A compiled ``StateGraph`` ready for ``graph.invoke(state)``.
    """
    if tools is None:
        tools = ALL_BATTLE_TOOLS

    tools_by_name = {t.name: t for t in tools}

    # Create node functions bound to the given max_tool_calls limit
    _build_context = _make_build_context(max_tool_calls)
    _tool_agent = _make_tool_agent(max_tool_calls)
    _strategy_synthesis = _make_strategy_synthesis(max_tool_calls)
    _plan_reconcile = _make_plan_reconcile(max_tool_calls)
    _should_continue = _make_should_continue(max_tool_calls)

    graph = StateGraph(BattleAgentState)

    # Nodes
    graph.add_node("build_context", _build_context)
    graph.add_node(
        "tool_agent",
        _bind(_tool_agent, llm=llm, tools=tools),
    )
    graph.add_node(
        "tool_execution",
        _bind(
            tool_execution, tools_by_name=tools_by_name, max_tool_calls=max_tool_calls
        ),
    )
    if enable_plan_reconcile:
        # EXP-060 feedback B2: plan_reconcile sits BETWEEN the tool loop and the
        # strategy node, judging whether my_plan still holds before strategy
        # commits to it. It never chooses an action (parse_action stays the
        # only deterministic action boundary).
        graph.add_node(
            "plan_reconcile",
            _bind(_plan_reconcile, llm=llm),
        )
    graph.add_node(
        "strategy_synthesis",
        _bind(_strategy_synthesis, llm=llm),
    )
    graph.add_node("parse_action", parse_action)

    # Edges (EXP-049b + EXP-060 feedback B2):
    # build_context → tool_agent ⇄ tool_execution → [plan_reconcile →]
    # strategy_synthesis → parse_action → END
    graph.set_entry_point("build_context")
    graph.add_edge("build_context", "tool_agent")
    if enable_plan_reconcile:
        graph.add_conditional_edges(
            "tool_agent",
            _should_continue,
            {"tools": "tool_execution", "strategy_synthesis": "plan_reconcile"},
        )
        graph.add_edge("plan_reconcile", "strategy_synthesis")
    else:
        # Legacy topology: tool loop exits straight to strategy synthesis.
        graph.add_conditional_edges(
            "tool_agent",
            _should_continue,
            {"tools": "tool_execution", "strategy_synthesis": "strategy_synthesis"},
        )
    graph.add_edge("tool_execution", "tool_agent")
    graph.add_edge("strategy_synthesis", "parse_action")
    graph.add_edge("parse_action", END)

    return graph.compile()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _bind(fn, **kwargs):
    """Bind keyword arguments to a graph node function."""

    def wrapped(state: BattleAgentState) -> dict:
        return fn(state, **kwargs)

    wrapped.__name__ = fn.__name__
    return wrapped
