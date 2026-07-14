from __future__ import annotations

import json

import pytest
from langchain_core.language_models.fake_chat_models import (
    FakeMessagesListChatModel,
)
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import RunnableLambda
from langchain_core.tools import StructuredTool

from pokechamp.agents import llm_logging
from pokechamp.agents.llm_logging import LLMLoggingCallback, TelemetryWriteError
from pokechamp.agents.react_agent import (
    _make_plan_reconcile,
    _make_should_continue,
    _make_strategy_synthesis,
    _make_tool_agent,
    tool_execution,
)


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


def _fail_fsync_once(monkeypatch, detail: str) -> OSError:
    real_fsync = llm_logging.os.fsync
    remaining_failures = 1
    failure = OSError(detail)

    def fail_once(fd):
        nonlocal remaining_failures
        if remaining_failures:
            remaining_failures -= 1
            raise failure
        return real_fsync(fd)

    monkeypatch.setattr(llm_logging.os, "fsync", fail_once)
    return failure


_BFF5B89_ZERO_BUDGET_CALLS = [
    {
        "name": "rapidspin",
        "args": {"[HAZARD CLEAR — removes entry hazards + +1 Spe]": ""},
        "id": "call_b350dde6",
        "type": "tool_call",
    },
    {
        "name": '{"switch":',
        "args": {
            '"gholdengo", "my_plan": "Gholdengo OHKOs Enamorus with Make '
            "It Rain, then cleans remaining walls. Gholdengo resists "
            "Fairy/Flying STABs. After Enamorus falls, handle remaining "
            'opponent Pokemon with Gholdengo/Kingambit."}': ""
        },
        "id": "call_292b08b7",
        "type": "tool_call",
    },
    {
        "name": "calculate_damage",
        "args": {
            "move_name": "suckerpunch",
            "source_species": "kingambit",
            "target_species": "keldeo",
        },
        "id": "call_72b7949f",
        "type": "tool_call",
    },
]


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
        self.bound_tools = None
        self.invocations = []

    def bind(self, **_kwargs):
        return self

    def bind_tools(self, tools):
        self.bound_tools = list(tools)
        return self

    def invoke(self, messages):
        self.invocations.append(messages)
        return self.responses.pop(0)


class _ProviderFailingChatModel(FakeMessagesListChatModel):
    def _generate(self, *args, **kwargs):
        raise RuntimeError("provider unavailable")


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


def _invoke_tool_agent(
    tmp_path,
    response,
    *,
    count=5,
    maximum=5,
    turn=1,
):
    callback = LLMLoggingCallback(
        str(tmp_path),
        battle_tag="battle-gen9ou-355",
        turn=turn,
        decision_index=0,
    )
    llm = _ScriptedLLM([response])
    node = RunnableLambda(
        lambda state: _make_tool_agent(max_tool_calls=maximum)(
            state,
            llm=llm,
            tools=[ECHO],
        )
    )
    result = node.invoke(
        {"messages": [], "tool_call_count": count},
        config={"callbacks": [callback]},
    )
    path = tmp_path / "langgraph_tool_log.jsonl"
    rows = (
        [json.loads(line) for line in path.read_text().splitlines()]
        if path.exists()
        else []
    )
    return result, rows, llm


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


def test_zero_budget_tool_agent_resolves_every_bff5b89_missing_pattern(tmp_path):
    response = AIMessage(
        content='Analysis complete. {"move":"rapidspin"}',
        tool_calls=_BFF5B89_ZERO_BUDGET_CALLS,
        usage_metadata={
            "input_tokens": 101,
            "output_tokens": 17,
            "total_tokens": 118,
        },
    )

    result, rows, llm = _invoke_tool_agent(tmp_path, response)

    assert result == {
        "messages": [response],
        "total_prompt_tokens": 101,
        "total_completion_tokens": 17,
        "llm_call_count": 1,
    }
    assert llm.bound_tools == [ECHO]
    assert "[BUDGET: 0 call(s) left." in llm.invocations[0][-1].content
    assert len(rows) == len(_BFF5B89_ZERO_BUDGET_CALLS)
    for call, row in zip(_BFF5B89_ZERO_BUDGET_CALLS, rows):
        assert row["battle_tag"] == "battle-gen9ou-355"
        assert row["turn"] == 1
        assert row["decision_index"] == 0
        assert row["tool_call"] == {
            "id": call["id"],
            "tool": call["name"],
            "args": call["args"],
        }
        assert row["disposition"] == "budget_exceeded"
        assert row["counts_toward_budget"] is False
        assert "No tool was executed" in row["tool_result"]
    assert (
        _make_should_continue(5)({"messages": [response], "tool_call_count": 5})
        == "strategy_synthesis"
    )


def test_positive_budget_tool_agent_leaves_resolution_to_execution_node(tmp_path):
    response = AIMessage(
        content="Check damage.",
        tool_calls=[_call("echo", "positive-budget")],
        usage_metadata={
            "input_tokens": 19,
            "output_tokens": 3,
            "total_tokens": 22,
        },
    )

    result, rows, llm = _invoke_tool_agent(
        tmp_path,
        response,
        count=4,
        maximum=5,
    )

    assert result["messages"] == [response]
    assert result["llm_call_count"] == 1
    assert "tool_call_count" not in result
    assert rows == []
    assert "[BUDGET: 1 call(s) left." in llm.invocations[0][-1].content
    assert (
        _make_should_continue(5)({"messages": [response], "tool_call_count": 4})
        == "tools"
    )


def test_plan_reconcile_tool_calls_are_resolved_without_behavior_change(tmp_path):
    call = {
        "name": "switch",
        "args": {"pokemon": "gholdengo"},
        "id": "plan-action-as-tool",
        "type": "tool_call",
    }
    response = AIMessage(
        content=(
            '{"plan_status":"revise","plan_revision_reason":"weather flipped",'
            '"revised_my_plan":"Pivot to the sun matchup."}'
        ),
        tool_calls=[call],
        usage_metadata={
            "input_tokens": 43,
            "output_tokens": 11,
            "total_tokens": 54,
        },
    )
    llm = _ScriptedLLM([response])
    callback = LLMLoggingCallback(
        str(tmp_path),
        battle_tag="battle-plan-terminal-audit",
        turn=9,
        decision_index=1,
    )
    node = RunnableLambda(
        lambda state: _make_plan_reconcile(max_tool_calls=5)(state, llm=llm)
    )

    result = node.invoke(
        {
            "my_plan": "rain sweep with Kingdra",
            "weather": "SUNNYDAY",
            "opp_revealed": {},
            "plan_invalidated": False,
            "plan_version": 2,
            "turn": 9,
        },
        config={"callbacks": [callback]},
    )
    rows = [
        json.loads(line)
        for line in (tmp_path / "langgraph_tool_log.jsonl").read_text().splitlines()
    ]

    assert response.content.startswith('{"plan_status":"revise"')
    assert response.tool_calls == [call]
    assert result["plan_status"] == "revise"
    assert result["plan_version"] == 3
    assert result["my_plan"] == "Pivot to the sun matchup."
    assert result["total_prompt_tokens"] == 43
    assert result["total_completion_tokens"] == 11
    assert result["llm_call_count"] == 1
    assert "messages" not in result
    assert "tool_call_count" not in result
    assert "chosen_action" not in result
    assert len(rows) == 1
    assert rows[0]["battle_tag"] == "battle-plan-terminal-audit"
    assert rows[0]["turn"] == 9
    assert rows[0]["decision_index"] == 1
    assert rows[0]["tool_call"] == {
        "id": call["id"],
        "tool": call["name"],
        "args": call["args"],
    }
    assert rows[0]["disposition"] == "budget_exceeded"
    assert rows[0]["counts_toward_budget"] is False
    assert "No tool was executed" in rows[0]["tool_result"]


def test_plan_reconcile_reraises_llm_telemetry_write_failure(tmp_path, monkeypatch):
    response = AIMessage(
        content='{"plan_status":"keep"}',
        tool_calls=[
            {
                "name": "switch",
                "args": {"pokemon": "gholdengo"},
                "id": "lost-plan-proposal",
                "type": "tool_call",
            }
        ],
    )
    llm = FakeMessagesListChatModel(responses=[response])
    callback = LLMLoggingCallback(
        str(tmp_path),
        battle_tag="battle-plan-write-failure",
        turn=9,
        decision_index=1,
    )
    node = RunnableLambda(
        lambda state: _make_plan_reconcile(max_tool_calls=5)(state, llm=llm)
    )
    failure = _fail_fsync_once(monkeypatch, "one-off LLM telemetry failure")

    with pytest.raises(
        TelemetryWriteError, match="langgraph_llm_log.jsonl"
    ) as exc_info:
        node.invoke(
            {
                "my_plan": "rain sweep with Kingdra",
                "weather": "SUNNYDAY",
                "opp_revealed": {},
                "plan_invalidated": False,
                "plan_version": 2,
                "turn": 9,
            },
            config={"callbacks": [callback]},
        )

    assert exc_info.value.__cause__ is failure


def test_plan_reconcile_preserves_provider_failure_fallback():
    llm = _ProviderFailingChatModel(responses=[AIMessage(content="unused")])
    result = _make_plan_reconcile(max_tool_calls=5)(
        {
            "my_plan": "rain sweep with Kingdra",
            "weather": "SUNNYDAY",
            "opp_revealed": {},
            "plan_invalidated": False,
            "plan_version": 2,
            "turn": 9,
        },
        llm=llm,
    )

    assert result == {
        "plan_status": "keep",
        "plan_revision_reason": "judge_failed: provider unavailable",
        "plan_version": 2,
        "plan_reconcile_signals": ["weather_overwritten"],
    }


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
    failure = _fail_fsync_once(monkeypatch, "custom-event disk full")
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

    with pytest.raises(
        TelemetryWriteError, match="langgraph_tool_log.jsonl"
    ) as exc_info:
        node.invoke(_strategy_state(), config={"callbacks": [callback]})

    assert exc_info.value.__cause__ is failure
