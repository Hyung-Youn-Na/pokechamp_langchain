from __future__ import annotations

import json

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import RunnableLambda
from langchain_core.tools import StructuredTool

from pokechamp.agents.llm_logging import LLMLoggingCallback
from pokechamp.agents.react_agent import _make_strategy_synthesis, tool_execution


def _echo(value: str) -> str:
    """Return the supplied value."""

    return value


def _no_data(value: str) -> str:
    """Return an explicit no-data payload."""

    return json.dumps({"no_data": True, "value": value})


def _boom(value: str) -> str:
    """Raise a deterministic tool error."""

    raise RuntimeError(value)


ECHO = StructuredTool.from_function(_echo, name="echo")
NO_DATA = StructuredTool.from_function(_no_data, name="no_data")
BOOM = StructuredTool.from_function(_boom, name="boom")


def _call(name: str, call_id: str = "call-1", value: str = "x") -> dict:
    return {
        "name": name,
        "args": {"value": value},
        "id": call_id,
        "type": "tool_call",
    }


def _invoke(tmp_path, messages, tools, *, count=0, maximum=5):
    callback = LLMLoggingCallback(
        str(tmp_path),
        battle_tag="battle-tool-audit",
        turn=4,
        decision_index=2,
    )
    node = RunnableLambda(
        lambda state: tool_execution(
            state,
            tools_by_name={tool.name: tool for tool in tools},
            max_tool_calls=maximum,
        )
    )
    result = node.invoke(
        {"messages": messages, "tool_call_count": count},
        config={"callbacks": [callback]},
    )
    rows = [
        json.loads(line)
        for line in (tmp_path / "langgraph_tool_log.jsonl").read_text().splitlines()
    ]
    assert len(rows) == 1
    row = rows[0]
    assert row["schema"] == "pokechamp-langgraph-tool-resolution-v1"
    assert row["battle_tag"] == "battle-tool-audit"
    assert row["turn"] == 4
    assert row["decision_index"] == 2
    assert row["tool_call"]["id"] == messages[-1].tool_calls[0]["id"]
    return result, row


class _ScriptedLLM:
    def __init__(self, responses):
        self.responses = list(responses)

    def bind(self, **_kwargs):
        return self

    def invoke(self, _messages):
        return self.responses.pop(0)


def _strategy_state():
    return {
        "messages": [],
        "memory_context": "",
        "state_prompt": "CURRENT TEAM: public state",
        "state_action_prompt": "Available moves: Earthquake",
        "constraint_prompt": "Return one legal action.",
        "my_plan": "",
        "plan_status": "keep",
    }


def _invoke_strategy(tmp_path, response):
    callback = LLMLoggingCallback(
        str(tmp_path),
        battle_tag="battle-terminal-tool-audit",
        turn=7,
        decision_index=3,
    )
    node = RunnableLambda(
        lambda state: _make_strategy_synthesis(max_tool_calls=5)(
            state,
            llm=_ScriptedLLM([response]),
        )
    )
    result = node.invoke(_strategy_state(), config={"callbacks": [callback]})
    rows = [
        json.loads(line)
        for line in (tmp_path / "langgraph_tool_log.jsonl").read_text().splitlines()
    ]
    return result, rows


def test_executed_tool_has_one_canonical_resolution(tmp_path):
    result, row = _invoke(
        tmp_path, [AIMessage(content="", tool_calls=[_call("echo")])], [ECHO]
    )

    assert row["disposition"] == "executed"
    assert row["counts_toward_budget"] is True
    assert row["tool_result"] == "x"
    assert result["tool_call_count"] == 1


def test_no_data_tool_has_one_canonical_resolution(tmp_path):
    result, row = _invoke(
        tmp_path,
        [AIMessage(content="", tool_calls=[_call("no_data")])],
        [NO_DATA],
    )

    assert row["disposition"] == "no_data"
    assert row["counts_toward_budget"] is False
    assert result["tool_call_count"] == 0


def test_duplicate_tool_has_one_canonical_resolution(tmp_path):
    previous = _call("echo", "call-old")
    pending = _call("echo", "call-new")
    messages = [
        AIMessage(content="", tool_calls=[previous]),
        ToolMessage(content="x", tool_call_id="call-old"),
        AIMessage(content="", tool_calls=[pending]),
    ]

    result, row = _invoke(tmp_path, messages, [ECHO])

    assert row["disposition"] == "duplicate"
    assert row["counts_toward_budget"] is False
    assert result["tool_call_count"] == 0


def test_unknown_tool_has_one_canonical_resolution(tmp_path):
    result, row = _invoke(
        tmp_path,
        [AIMessage(content="", tool_calls=[_call("missing")])],
        [],
    )

    assert row["disposition"] == "unknown_tool"
    assert row["counts_toward_budget"] is False
    assert result["tool_call_count"] == 0


def test_budget_skipped_tool_has_one_canonical_resolution(tmp_path):
    result, row = _invoke(
        tmp_path,
        [AIMessage(content="", tool_calls=[_call("echo")])],
        [ECHO],
        count=5,
        maximum=5,
    )

    assert row["disposition"] == "budget_exceeded"
    assert row["counts_toward_budget"] is False
    assert result["tool_call_count"] == 0


def test_tool_error_has_one_canonical_resolution(tmp_path):
    result, row = _invoke(
        tmp_path,
        [AIMessage(content="", tool_calls=[_call("boom", value="broken")])],
        [BOOM],
    )

    assert row["disposition"] == "execution_error"
    assert row["counts_toward_budget"] is False
    assert "broken" in row["tool_result"]
    assert result["tool_call_count"] == 0


def test_strategy_tool_calls_are_resolved_without_execution_or_action_change(tmp_path):
    calls = [
        _call("calculate_damage", "post-budget-1", "earthquake"),
        {
            "name": "move",
            "args": {"move": "earthquake"},
            "id": "action-as-tool",
            "type": "tool_call",
        },
        {
            "name": 'json_output {"move":"earthquake"}',
            "args": {"unexpected": True},
            "id": "json-as-name",
            "type": "tool_call",
        },
    ]
    response = AIMessage(content='{"move":"earthquake"}', tool_calls=calls)

    result, rows = _invoke_strategy(tmp_path, response)

    assert result["messages"] == [response]
    assert result["reasoning"] == '{"move":"earthquake"}'
    assert "tool_call_count" not in result
    assert len(rows) == len(calls)
    for call, row in zip(calls, rows):
        assert row["battle_tag"] == "battle-terminal-tool-audit"
        assert row["turn"] == 7
        assert row["decision_index"] == 3
        assert row["tool_call"] == {
            "id": call["id"],
            "tool": call["name"],
            "args": call["args"],
        }
        assert row["disposition"] == "budget_exceeded"
        assert row["counts_toward_budget"] is False
        assert "No tool was executed" in row["tool_result"]


def test_strategy_resolves_each_proposal_even_when_call_ids_repeat(tmp_path):
    calls = [
        _call("calculate_damage", "repeated-id", "earthquake"),
        _call("get_move_details", "repeated-id", "earthquake"),
    ]

    _, rows = _invoke_strategy(
        tmp_path,
        AIMessage(content='{"move":"earthquake"}', tool_calls=calls),
    )

    assert len(rows) == 2
    assert [row["tool_call"]["id"] for row in rows] == [
        "repeated-id",
        "repeated-id",
    ]
    assert [row["tool_call"]["tool"] for row in rows] == [
        "calculate_damage",
        "get_move_details",
    ]


def test_strategy_resolves_tool_calls_from_pre_retry_and_retry_responses(tmp_path):
    callback = LLMLoggingCallback(
        str(tmp_path),
        battle_tag="battle-terminal-tool-audit",
        turn=7,
        decision_index=3,
    )
    first = AIMessage(
        content="not json",
        tool_calls=[_call("simulate_turn", "pre-retry", "earthquake")],
    )
    second = AIMessage(
        content='{"move":"earthquake"}',
        tool_calls=[_call("evaluate_position", "retry", "earthquake")],
    )
    node = RunnableLambda(
        lambda state: _make_strategy_synthesis(max_tool_calls=5)(
            state,
            llm=_ScriptedLLM([first, second]),
        )
    )

    result = node.invoke(_strategy_state(), config={"callbacks": [callback]})
    rows = [
        json.loads(line)
        for line in (tmp_path / "langgraph_tool_log.jsonl").read_text().splitlines()
    ]

    assert result["messages"] == [second]
    assert result["llm_call_count"] == 2
    assert [row["tool_call"]["id"] for row in rows] == ["pre-retry", "retry"]
    assert all(row["disposition"] == "budget_exceeded" for row in rows)


def test_strategy_fails_closed_when_tool_resolution_cannot_be_logged(
    tmp_path, monkeypatch
):
    callback = LLMLoggingCallback(
        str(tmp_path),
        battle_tag="battle-terminal-tool-audit",
        turn=7,
        decision_index=3,
    )
    monkeypatch.setattr(
        callback,
        "_write_log",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )
    response = AIMessage(
        content='{"move":"earthquake"}',
        tool_calls=[_call("move", "post-budget-action", "earthquake")],
    )
    node = RunnableLambda(
        lambda state: _make_strategy_synthesis(max_tool_calls=5)(
            state,
            llm=_ScriptedLLM([response]),
        )
    )

    with pytest.raises(OSError, match="disk full"):
        node.invoke(_strategy_state(), config={"callbacks": [callback]})
