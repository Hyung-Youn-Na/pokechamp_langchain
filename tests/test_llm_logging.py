import json

import pytest

from pokechamp.agents import llm_logging
from pokechamp.agents.llm_logging import LLMLoggingCallback, TelemetryWriteError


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
    assert rows[0]["llm_call_in_turn"] == 1
    assert rows[0]["llm_call_status"] == "error"
    assert rows[0]["user_prompt"] == "prompt"
    assert rows[0]["error_type"] == "RuntimeError"
    encoded = rows[0]["invocation_params"]["tools"][0]
    assert encoded["python_type"].endswith("._NonJsonTool")
    assert "_NonJsonTool" in encoded["repr"]
    assert callback.call_count == 1
    assert callback.error_count == 1
    assert callback.prompt_tokens == 0
    assert callback.completion_tokens == 0


def test_new_log_directory_fsync_failure_preserves_cause(tmp_path, monkeypatch):
    callback = LLMLoggingCallback(str(tmp_path), battle_tag="battle-test", turn=3)
    real_fsync = llm_logging.os.fsync
    failure = OSError("directory fsync failed")
    fsync_calls = 0

    def fail_second_fsync(fd):
        nonlocal fsync_calls
        fsync_calls += 1
        if fsync_calls == 2:
            raise failure
        return real_fsync(fd)

    monkeypatch.setattr(llm_logging.os, "fsync", fail_second_fsync)

    with pytest.raises(TelemetryWriteError) as exc_info:
        callback._write_log({"event": "new-log"})

    assert fsync_calls == 2
    assert exc_info.value.__cause__ is failure
