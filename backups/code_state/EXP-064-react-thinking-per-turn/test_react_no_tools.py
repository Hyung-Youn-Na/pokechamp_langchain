"""Unit tests for the tool-free ReAct path (EXP-063).

Covers the ``enable_tool_loop`` flag: when False, the graph skips the
tool_agent ⇄ tool_execution loop, build_context pre-computes battle data,
and strategy_synthesis decides directly on it.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from pokechamp.agents.react_agent import (
    REACT_SYSTEM_PROMPT,
    REACT_SYSTEM_PROMPT_NOTOOLS,
    _build_precomputed_data_block,
    _make_build_context,
    create_react_agent,
)


def _dummy_state() -> dict:
    return {
        "state_prompt": "STATE",
        "state_action_prompt": "ACTION",
        "constraint_prompt": "CONSTRAINT",
        "available_moves": [
            {"id": "earthquake", "category": "PHYSICAL", "base_power": 100},
            {"id": "toxic", "category": "STATUS", "base_power": None},
        ],
        "opponent_pokemon": {"species": "tyranitar"},
    }


def test_tool_free_graph_topology_drops_tool_nodes():
    """Tool-free mode must NOT register tool_agent / tool_execution."""
    graph = create_react_agent(MagicMock(), enable_tool_loop=False)
    nodes = set(graph.nodes) - {"__start__", "__end__"}
    assert "build_context" in nodes
    assert "strategy_synthesis" in nodes
    assert "parse_action" in nodes
    # the tool loop nodes are absent
    assert "tool_agent" not in nodes
    assert "tool_execution" not in nodes


def test_standard_graph_topology_keeps_tool_nodes():
    """Standard mode (default) must still register the full tool loop."""
    graph = create_react_agent(MagicMock(), enable_tool_loop=True)
    nodes = set(graph.nodes) - {"__start__", "__end__"}
    assert "tool_agent" in nodes
    assert "tool_execution" in nodes
    assert "strategy_synthesis" in nodes


def test_notools_prompt_has_no_tool_instructions():
    """The tool-free system prompt must not advertise tool calling."""
    assert "calculate_damage" not in REACT_SYSTEM_PROMPT_NOTOOLS
    assert "Available Tools" not in REACT_SYSTEM_PROMPT_NOTOOLS
    # but it must keep the mandatory JSON output contract
    assert "JSON" in REACT_SYSTEM_PROMPT_NOTOOLS
    assert "my_plan" in REACT_SYSTEM_PROMPT_NOTOOLS


def test_build_context_tool_free_sets_precomputed_key():
    """In tool-free mode build_context returns a precomputed_data key."""
    bc = _make_build_context(max_tool_calls=5, enable_tool_loop=False)
    out = bc(_dummy_state())
    assert "messages" in out
    assert "precomputed_data" in out
    # context is unset in tests → block is the safe empty string
    assert out["precomputed_data"] == ""


def test_build_context_standard_omits_precomputed_key():
    """In standard mode build_context must NOT emit precomputed_data."""
    bc = _make_build_context(max_tool_calls=5, enable_tool_loop=True)
    out = bc(_dummy_state())
    assert "messages" in out
    assert "precomputed_data" not in out


def test_build_precomputed_block_safe_without_context():
    """_build_precomputed_data_block must never raise — returns '' when
    the battle context is unset (tests, no live battle)."""
    assert _build_precomputed_data_block(_dummy_state()) == ""
    assert _build_precomputed_data_block({}) == ""


def test_build_context_uses_notools_prompt_when_disabled():
    """Tool-free mode must use the NOTOOLS system prompt variant."""
    bc_off = _make_build_context(max_tool_calls=5, enable_tool_loop=False)
    out_off = bc_off(_dummy_state())
    sys_off = out_off["messages"][0].content
    assert sys_off == REACT_SYSTEM_PROMPT_NOTOOLS

    bc_on = _make_build_context(max_tool_calls=5, enable_tool_loop=True)
    out_on = bc_on(_dummy_state())
    sys_on = out_on["messages"][0].content
    # standard mode formats REACT_SYSTEM_PROMPT with max_tools
    assert "tools" in sys_on.lower()
    assert sys_on != REACT_SYSTEM_PROMPT_NOTOOLS
