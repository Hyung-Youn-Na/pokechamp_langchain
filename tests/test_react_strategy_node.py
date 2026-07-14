"""Unit tests for the strategy-synthesis graph split (EXP-049b, design B).

Covers the new graph topology (build_context → tool_agent ⇄ tool_execution →
strategy_synthesis → parse_action) and the STRATEGY_SYSTEM_PROMPT that forces
my_plan to be a long-term win path.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage

from pokechamp.agents.react_agent import (
    STRATEGY_SYSTEM_PROMPT,
    _make_strategy_synthesis,
    create_react_agent,
)


class _ScriptedLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.invocations = []

    def bind(self, **_kwargs):
        return self

    def invoke(self, messages):
        self.invocations.append(messages)
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def _message(content: str, prompt_tokens: int, completion_tokens: int) -> AIMessage:
    return AIMessage(
        content=content,
        usage_metadata={
            "input_tokens": prompt_tokens,
            "output_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    )


def _strategy_state():
    return {
        "messages": [],
        "memory_context": "",
        "state_prompt": "CURRENT TEAM: only the public battle state",
        "state_action_prompt": "Available moves: Earthquake",
        "constraint_prompt": "Return one legal action.",
        "my_plan": "",
        "plan_status": "keep",
    }


def test_graph_topology_has_strategy_split():
    """EXP-049b splits the legacy agent node into tool_agent + strategy_synthesis."""
    graph = create_react_agent(MagicMock())
    nodes = set(graph.nodes) - {"__start__", "__end__"}
    assert "tool_agent" in nodes
    assert "strategy_synthesis" in nodes
    assert "tool_execution" in nodes
    assert "build_context" in nodes
    assert "parse_action" in nodes
    # legacy monolithic agent node must be gone
    assert "agent" not in nodes


def test_strategy_prompt_forces_longterm_plan():
    """STRATEGY_SYSTEM_PROMPT must steer my_plan away from single-turn restatement."""
    assert "LONG-TERM" in STRATEGY_SYSTEM_PROMPT
    assert "my_plan" in STRATEGY_SYSTEM_PROMPT
    assert "NOT this turn" in STRATEGY_SYSTEM_PROMPT
    # concrete GOOD/BAD contrast so the model has an anchor
    assert "GOOD my_plan" in STRATEGY_SYSTEM_PROMPT
    assert "BAD my_plan" in STRATEGY_SYSTEM_PROMPT


def test_strategy_node_signature():
    """strategy_synthesis node must be constructable and bound to an llm."""
    node_fn = _make_strategy_synthesis(max_tool_calls=5)
    assert callable(node_fn)


def test_strategy_retry_preserves_context_and_sums_all_usage():
    llm = _ScriptedLLM(
        [
            _message("not json", 11, 2),
            _message('{"move":"earthquake"}', 7, 3),
        ]
    )

    result = _make_strategy_synthesis(5)(_strategy_state(), llm=llm)

    assert len(llm.invocations) == 2
    assert "CURRENT TEAM" in llm.invocations[1][1].content
    assert result["llm_call_count"] == 2
    assert result["total_prompt_tokens"] == 18
    assert result["total_completion_tokens"] == 5
    assert result["reasoning"] == '{"move":"earthquake"}'


def test_strategy_valid_first_response_is_counted_once():
    llm = _ScriptedLLM([_message('{"move":"earthquake"}', 7, 3)])

    result = _make_strategy_synthesis(5)(_strategy_state(), llm=llm)

    assert len(llm.invocations) == 1
    assert result["llm_call_count"] == 1
    assert result["total_prompt_tokens"] == 7
    assert result["total_completion_tokens"] == 3


def test_strategy_retry_error_is_not_silently_hidden():
    llm = _ScriptedLLM([_message("not json", 11, 2), RuntimeError("busy")])

    with pytest.raises(RuntimeError, match="busy"):
        _make_strategy_synthesis(5)(_strategy_state(), llm=llm)
