from __future__ import annotations

import json

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import RunnableLambda
from langchain_core.tools import StructuredTool

from pokechamp.agents.llm_logging import LLMLoggingCallback
from pokechamp.agents.react_agent import tool_execution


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
