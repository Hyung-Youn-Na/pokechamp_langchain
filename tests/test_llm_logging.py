import json

from pokechamp.agents.llm_logging import LLMLoggingCallback


class _NonJsonTool:
    pass


def test_llm_error_logging_serializes_callback_tool_objects(tmp_path):
    callback = LLMLoggingCallback(str(tmp_path), battle_tag="battle-test", turn=3)
    callback.on_llm_start(
        {},
        ["prompt"],
        run_id="run-1",
        invocation_params={"tools": [_NonJsonTool()]},
    )

    callback.on_llm_error(RuntimeError("provider failed"), run_id="run-1")

    rows = [
        json.loads(line)
        for line in (tmp_path / "langgraph_llm_log.jsonl").read_text().splitlines()
    ]
    assert len(rows) == 1
    assert rows[0]["error_type"] == "RuntimeError"
    encoded = rows[0]["invocation_params"]["tools"][0]
    assert encoded["python_type"].endswith("._NonJsonTool")
    assert "_NonJsonTool" in encoded["repr"]
