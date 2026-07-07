"""Unit tests for the strategy deliberation loop (EXP-067)."""

from __future__ import annotations

from unittest.mock import MagicMock

from langchain_core.messages import AIMessage

from pokechamp.agents.react_agent import (
    STRATEGY_CRITIQUE_PROMPT,
    STRATEGY_PROPOSE_PROMPT,
    _STATUS_STRATEGIC_LABEL,
    _build_precomputed_data_block,
    create_strategy_loop_agent,
    strategy_final,
)


def test_strategy_loop_topology():
    """Strategy loop has propose/critique/final and NO tool nodes."""
    graph = create_strategy_loop_agent(MagicMock())
    nodes = set(graph.nodes) - {"__start__", "__end__"}
    for required in (
        "build_context",
        "strategy_propose",
        "strategy_critique",
        "strategy_final",
        "parse_action",
    ):
        assert required in nodes
    # the tool loop is absent
    assert "tool_agent" not in nodes
    assert "tool_execution" not in nodes


def test_strategy_prompts_have_checklist_and_status_guidance():
    """Critique uses a checklist; build/propose steer away from damage bias."""
    assert "SETUP THREAT" in STRATEGY_CRITIQUE_PROMPT
    assert "DAMAGE BIAS" in STRATEGY_CRITIQUE_PROMPT
    assert "approved" in STRATEGY_CRITIQUE_PROMPT
    assert "status" in STRATEGY_PROPOSE_PROMPT.lower() or "setup" in STRATEGY_PROPOSE_PROMPT.lower()


def test_status_label_covers_setup_counters():
    """The setup-counter moves that EXP-064 neglected are labelled."""
    for move in ("roar", "encore", "willowisp", "haze", "calmmind", "knockoff"):
        assert move in _STATUS_STRATEGIC_LABEL, move


def test_precomputed_block_safe_without_context():
    """_build_precomputed_data_block must never raise in tests (no battle)."""
    assert _build_precomputed_data_block({"available_moves": []}) == ""
    assert _build_precomputed_data_block({}) == ""


def test_strategy_final_picks_last_proposal_skipping_critique():
    """strategy_final extracts the move from the last PROPOSER output,
    skipping critique messages (which carry an 'approved' key)."""
    proposal = AIMessage(content='{"move": "encore", "reasoning": "lock setup"}')
    critique = AIMessage(content='{"approved": false, "failed_check": "1", "issue": "x", "alternative": "roar"}')
    state = {"messages": [proposal, critique]}
    out = strategy_final(state)
    import json

    parsed = json.loads(out["messages"][0].content)
    assert parsed.get("move") == "encore"
