"""Unit tests for the plan_reconcile node + plan versioning (EXP-060 feedback B1/B2/B3).

Covers:
- graph topology: plan_reconcile sits between the tool loop and strategy.
- detect_plan_reconcile_signals: conservative signal detection (weather
  overwrite, item reveal, plan_invalidated), empty when nothing contradicts.
- the node skips the LLM judge when no signal is present (cost guard) and
  surfaces a revised plan + bumped version on revise/abandon.
- _parse_plan_reconcile: lenient (defaults to keep on any malformed output).
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from pokechamp.agents.react_agent import (
    PLAN_RECONCILE_SYSTEM_PROMPT,
    _make_plan_reconcile,
    _parse_plan_reconcile,
    create_react_agent,
    detect_plan_reconcile_signals,
)


# ---------------------------------------------------------------------------
# B2: graph topology
# ---------------------------------------------------------------------------


def test_graph_has_plan_reconcile_node():
    """EXP-060 feedback B2: plan_reconcile node exists in the compiled graph.
    (Edge ordering — plan_reconcile → strategy_synthesis — is exercised by the
    node tests below + smoke; CompiledStateGraph does not expose ``edges``.)"""
    graph = create_react_agent(MagicMock())
    nodes = set(graph.nodes) - {"__start__", "__end__"}
    assert "plan_reconcile" in nodes
    assert "strategy_synthesis" in nodes
    assert "parse_action" in nodes  # the deterministic action boundary stays


def test_graph_omits_plan_reconcile_when_disabled():
    """The ablation switch (C1) drops plan_reconcile and keeps the legacy
    tool_agent → strategy_synthesis topology."""
    graph = create_react_agent(MagicMock(), enable_plan_reconcile=False)
    nodes = set(graph.nodes) - {"__start__", "__end__"}
    assert "plan_reconcile" not in nodes
    # core nodes unchanged
    assert {"build_context", "tool_agent", "tool_execution",
            "strategy_synthesis", "parse_action"} <= nodes


# ---------------------------------------------------------------------------
# B2: deterministic signal detector
# ---------------------------------------------------------------------------


def test_no_signals_when_nothing_contradicts():
    state = {"my_plan": "Set hazards then sweep.", "weather": "None",
             "opp_revealed": {}, "plan_invalidated": False}
    assert detect_plan_reconcile_signals(state) == []


def test_signal_on_own_ko():
    state = {"my_plan": "x", "plan_invalidated": True}
    assert "own_active_changed_ko" in detect_plan_reconcile_signals(state)


def test_signal_on_weather_overwrite():
    """Plan built around rain, but current weather is sun → signal."""
    state = {
        "my_plan": "Set rain with Pelipper then sweep with Swift Swim Kingdra.",
        "weather": "SUNNYDAY",  # parsed by substring 'sun'
        "opp_revealed": {},
    }
    signals = detect_plan_reconcile_signals(state)
    assert "weather_overwritten" in signals


def test_no_weather_signal_when_weather_matches_plan():
    state = {
        "my_plan": "rain team: Pelipper Drizzle then Kingdra Swift Swim",
        "weather": "RAINDANCE",
        "opp_revealed": {},
    }
    assert "weather_overwritten" not in detect_plan_reconcile_signals(state)


def test_signal_on_line_changing_item_reveal():
    state = {
        "my_plan": "Outspeed and KO.",
        "weather": "",
        "opp_revealed": {"garchomp": {"moves": ["swordsdance"], "item": "Choice Scarf"}},
    }
    signals = detect_plan_reconcile_signals(state)
    assert "item_reveal_changes_line" in signals


# --- EXP-063 sensitivity pass: broadened triggers ---


def test_signal_on_setup_move_reveal():
    state = {
        "my_plan": "Stall out the opponent.",
        "weather": "",
        "opp_revealed": {"dragonite": {"moves": ["Dragon Dance", "Earthquake"], "item": ""}},
    }
    signals = detect_plan_reconcile_signals(state)
    assert "opp_setup_move_reveal" in signals


def test_signal_on_opp_tera_reveal():
    state = {
        "my_plan": "KO with super-effective Ice move.",
        "weather": "",
        "opp_revealed": {"dragapult": {"moves": [], "item": "", "tera": "Steel"}},
    }
    signals = detect_plan_reconcile_signals(state)
    assert "opp_tera_reveal" in signals


def test_signal_on_own_active_low_hp():
    state = {
        "my_plan": "Sweep with this active mon.",
        "weather": "",
        "opp_revealed": {},
        "active_pokemon": {"hp_fraction": 0.2},
    }
    signals = detect_plan_reconcile_signals(state)
    assert "own_active_low_hp" in signals


def test_signal_on_stale_plan():
    state = {
        "my_plan": "Long-term plan.",
        "weather": "",
        "opp_revealed": {},
        "plan_turn": 2,
        "turn": 10,
    }
    signals = detect_plan_reconcile_signals(state)
    assert "plan_stale" in signals


def test_no_low_hp_signal_when_healthy():
    state = {
        "my_plan": "x",
        "weather": "",
        "opp_revealed": {},
        "active_pokemon": {"hp_fraction": 0.9},
    }
    assert "own_active_low_hp" not in detect_plan_reconcile_signals(state)


# ---------------------------------------------------------------------------
# B2: node behavior (no-signal → skip LLM; signal → judge)
# ---------------------------------------------------------------------------


def test_node_keeps_without_llm_call_when_no_signal():
    """Cost guard: when no contradiction candidate exists, the node must NOT
    invoke the LLM and must return keep."""
    llm = MagicMock()
    node = _make_plan_reconcile(max_tool_calls=5)
    state = {
        "my_plan": "Set Stealth Rock then sweep.",
        "weather": "",
        "opp_revealed": {},
        "plan_invalidated": False,
        "plan_version": 0,
    }
    result = node(state, llm=llm)
    assert result["plan_status"] == "keep"
    assert result["plan_version"] == 0
    assert result["plan_reconcile_signals"] == []
    assert not llm.bind.called  # no judge call at all


def test_node_keeps_with_empty_plan():
    """No plan yet (pre-teampreview) → keep, no LLM."""
    llm = MagicMock()
    node = _make_plan_reconcile(max_tool_calls=5)
    result = node({"my_plan": "", "plan_version": 0}, llm=llm)
    assert result["plan_status"] == "keep"
    assert not llm.bind.called


def test_node_calls_judge_and_revises_on_signal():
    """When a signal exists, the LLM judge runs; a revised plan bumps version."""
    fake_response = MagicMock()
    fake_response.content = (
        '{"plan_status": "revise", '
        '"plan_revision_reason": "weather flipped to sun", '
        '"revised_my_plan": "Pivot to Torkoal sun plan.", '
        '"confidence": 0.8}'
    )
    fake_response.usage_metadata = None
    json_llm = MagicMock()
    json_llm.invoke.return_value = fake_response
    llm = MagicMock()
    llm.bind.return_value = json_llm

    node = _make_plan_reconcile(max_tool_calls=5)
    state = {
        "my_plan": "rain sweep with Kingdra",
        "weather": "SUNNYDAY",
        "opp_revealed": {},
        "plan_invalidated": False,
        "plan_version": 0,
        "turn": 4,
    }
    result = node(state, llm=llm)
    assert llm.bind.called
    assert result["plan_status"] == "revise"
    assert result["plan_version"] == 1
    assert result["my_plan"] == "Pivot to Torkoal sun plan."
    assert "weather_overwritten" in result["plan_reconcile_signals"]


def test_node_keeps_when_judge_says_keep_despite_signal():
    """Signal present but judge returns keep → no plan/version change."""
    fake_response = MagicMock()
    fake_response.content = '{"plan_status": "keep", "plan_revision_reason": "", "confidence": 0.9}'
    fake_response.usage_metadata = None
    json_llm = MagicMock()
    json_llm.invoke.return_value = fake_response
    llm = MagicMock()
    llm.bind.return_value = json_llm

    node = _make_plan_reconcile(max_tool_calls=5)
    state = {"my_plan": "rain sweep", "weather": "SUNNYDAY", "plan_version": 2}
    result = node(state, llm=llm)
    assert result["plan_status"] == "keep"
    assert result["plan_version"] == 2
    assert "my_plan" not in result  # unchanged


def test_node_falls_back_to_keep_on_judge_exception():
    json_llm = MagicMock()
    json_llm.invoke.side_effect = RuntimeError("API down")
    llm = MagicMock()
    llm.bind.return_value = json_llm

    node = _make_plan_reconcile(max_tool_calls=5)
    state = {"my_plan": "rain sweep", "weather": "SUNNYDAY", "plan_version": 1}
    result = node(state, llm=llm)
    assert result["plan_status"] == "keep"
    assert result["plan_version"] == 1
    assert "judge_failed" in result["plan_revision_reason"]


# ---------------------------------------------------------------------------
# B2: parser leniency
# ---------------------------------------------------------------------------


def test_parse_plan_reconcile_revise():
    text = '{"plan_status": "revise", "plan_revision_reason": "r", "revised_my_plan": "new", "confidence": 0.5}'
    out = _parse_plan_reconcile(text)
    assert out["plan_status"] == "revise"
    assert out["revised_my_plan"] == "new"


def test_parse_plan_reconcile_malformed_defaults_to_keep():
    assert _parse_plan_reconcile("not json")["plan_status"] == "keep"
    assert _parse_plan_reconcile("")["plan_status"] == "keep"
    # invalid status value → keep
    out = _parse_plan_reconcile('{"plan_status": "explode"}')
    assert out["plan_status"] == "keep"


def test_parse_plan_reconcile_ignores_revised_plan_on_keep():
    """A revised_my_plan attached to a keep verdict must be ignored."""
    out = _parse_plan_reconcile(
        '{"plan_status": "keep", "revised_my_plan": "should be ignored"}'
    )
    assert out["plan_status"] == "keep"
    assert out["revised_my_plan"] == ""


# ---------------------------------------------------------------------------
# B1/B3: prompt + memory fields
# ---------------------------------------------------------------------------


def test_reconcile_prompt_does_not_pick_action():
    """The reconcile judge must not choose a move/switch — only judge the plan."""
    assert "do NOT" in PLAN_RECONCILE_SYSTEM_PROMPT.lower() or "do not" in PLAN_RECONCILE_SYSTEM_PROMPT.lower()
    assert "plan_status" in PLAN_RECONCILE_SYSTEM_PROMPT


def test_battle_memory_has_plan_version_and_history():
    """EXP-060 feedback B1: BattleMemory tracks plan_version + plan_history."""
    from pokechamp.battle_memory import BattleMemory

    m = BattleMemory()
    assert m.plan_version == 0
    assert m.plan_history == []
    assert m.my_plan == ""
