"""LLM prompt/output logging callback for LangGraph agents.

Provides ``LLMLoggingCallback`` — a LangChain ``BaseCallbackHandler``
that intercepts every LLM call made inside a LangGraph graph and writes
structured JSON logs to a file, matching the ``llm_log.jsonl`` format
used by ``LLMPlayer._log_llm_call()``.

Usage::

    from pokechamp.agents.llm_logging import LLMLoggingCallback

    callback = LLMLoggingCallback(
        log_dir="./battle_log/langchain",
        battle_tag="battle-gen9ou-12345",
        turn=5,
    )
    result = graph.invoke(state, config={"callbacks": [callback]})

The callback writes one line per LLM call to ``{log_dir}/langgraph_llm_log.jsonl``.
"""

from __future__ import annotations

import datetime
import json
import os
import threading
from typing import Any, Dict, List, Mapping, Optional, Sequence

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    ToolMessage,
)
from langchain_core.outputs import LLMResult


_LOG_WRITE_LOCK = threading.Lock()
TOOL_RESOLUTION_EVENT_NAME = "pokechamp_tool_resolution_v1"


class TelemetryWriteError(RuntimeError):
    """Raised when an audit telemetry record cannot be durably appended."""


def _json_fallback(value: Any) -> Dict[str, str]:
    """Preserve the identity of callback objects that are not JSON-native."""

    return {
        "python_type": f"{type(value).__module__}.{type(value).__qualname__}",
        "repr": repr(value),
    }


def _messages_to_dict(messages: Sequence[BaseMessage]) -> List[Dict[str, Any]]:
    """Convert LangChain messages to a serialisable list of dicts."""
    result = []
    for msg in messages:
        entry: Dict[str, Any] = {
            "role": msg.type,  # "system", "human", "ai", "tool"
            "content": msg.content,
        }
        if isinstance(msg, AIMessage) and msg.tool_calls:
            entry["tool_calls"] = msg.tool_calls
        if isinstance(msg, ToolMessage):
            entry["tool_call_id"] = msg.tool_call_id
            entry["name"] = msg.name
        result.append(entry)
    return result


class LLMLoggingCallback(BaseCallbackHandler):
    """LangChain callback that logs every LLM prompt and response.

    Thread-safe — uses a lock around file writes so concurrent agent
    nodes don't interleave output.
    """

    def __init__(
        self,
        log_dir: str,
        battle_tag: str = "",
        turn: int = 0,
        decision_index: int = 0,
        log_file_name: str = "langgraph_llm_log.jsonl",
    ):
        """
        Args:
            log_dir: Directory to write the log file into.
            battle_tag: Current battle identifier.
            turn: Current turn number.
            decision_index: Index of this decision within the turn
                (0 for first decision, 1+ when choose_move() is called
                multiple times in the same turn, e.g. after Volt Switch
                or force switch).
            log_file_name: Name of the JSONL log file.
        """
        self.log_dir = log_dir
        self.battle_tag = battle_tag
        self.turn = turn
        self.decision_index = decision_index
        self.log_file_name = log_file_name
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._call_counter = 0
        self._error_counter = 0
        self._prompt_tokens = 0
        self._completion_tokens = 0
        # These logs are part of the experiment's audit boundary.  LangChain
        # callback errors are fail-open by default, which could let gameplay
        # continue after a canonical tool resolution failed to reach disk.
        self.raise_error = True

        # Stash prompts from on_llm_start so on_llm_end can pair them
        self._pending_prompts: Dict[str, Dict[str, Any]] = {}

        # Ensure log directory exists
        os.makedirs(self.log_dir, exist_ok=True)

    @property
    def call_count(self) -> int:
        """Return terminal provider attempts observed by this callback."""

        with self._state_lock:
            return self._call_counter

    @property
    def error_count(self) -> int:
        """Return provider attempts that terminated with an error."""

        with self._state_lock:
            return self._error_counter

    @property
    def prompt_tokens(self) -> int:
        """Return prompt tokens reported by completed provider attempts."""

        with self._state_lock:
            return self._prompt_tokens

    @property
    def completion_tokens(self) -> int:
        """Return completion tokens reported by completed provider attempts."""

        with self._state_lock:
            return self._completion_tokens

    def _next_call_index(self, *, failed: bool) -> int:
        with self._state_lock:
            self._call_counter += 1
            if failed:
                self._error_counter += 1
            return self._call_counter

    @staticmethod
    def _run_key(run_id: Any) -> str:
        return str(run_id) if run_id is not None else "anonymous"

    def _take_pending(self, run_id: Any) -> Dict[str, Any]:
        run_key = self._run_key(run_id)
        with self._state_lock:
            return self._pending_prompts.pop(run_key, None) or {}

    @staticmethod
    def _prompt_fields(
        pending: Mapping[str, Any],
    ) -> tuple[str, str, Any, str]:
        """Extract the common prompt fields used by success and error rows."""

        system_prompt = ""
        user_prompt = ""
        messages_log = pending.get("messages")
        start_time = str(pending.get("start_time", ""))
        if messages_log:
            for message in messages_log:
                if not isinstance(message, Mapping):
                    continue
                content = message.get("content", "")
                if not isinstance(content, str):
                    content = json.dumps(
                        content,
                        ensure_ascii=False,
                        default=_json_fallback,
                    )
                if message.get("role") == "system":
                    system_prompt += content
                elif message.get("role") == "human":
                    user_prompt += content
        if not system_prompt and not user_prompt:
            prompts_text = pending.get("prompts_text", [])
            if isinstance(prompts_text, list) and prompts_text:
                user_prompt = "\n---\n".join(str(prompt) for prompt in prompts_text)
        return system_prompt, user_prompt, messages_log, start_time

    # ------------------------------------------------------------------
    # Callback interface
    # ------------------------------------------------------------------

    def on_llm_start(
        self,
        serialized: Dict[str, Any],
        prompts: List[str],
        *,
        run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        """Called when an LLM invocation starts. Store the prompts."""
        run_key = self._run_key(run_id)

        # Also grab messages if available (from invoke with message objects)
        messages = kwargs.get("messages", None)
        with self._state_lock:
            self._pending_prompts[run_key] = {
                "prompts_text": prompts,
                "messages": _messages_to_dict(messages) if messages else None,
                "invocation_params": kwargs.get("invocation_params", {}),
                "start_time": datetime.datetime.now().isoformat(),
            }

    def on_llm_end(
        self,
        response: LLMResult,
        *,
        run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        """Called when an LLM invocation finishes. Log everything."""
        pending = self._take_pending(run_id)
        call_index = self._next_call_index(failed=False)
        system_prompt, user_prompt, messages_log, start_time = self._prompt_fields(
            pending
        )

        # Extract LLM response
        llm_response = ""
        tool_calls_log = []
        provider_metadata: Dict[str, Any] = {}

        if response.generations:
            for gen_list in response.generations:
                for gen in gen_list:
                    msg = gen.message
                    llm_response += msg.content or ""
                    metadata = getattr(msg, "response_metadata", {}) or {}
                    for key in ("provider_model", "endpoint_mode"):
                        if key in metadata:
                            provider_metadata[key] = metadata[key]

                    # Capture tool calls from the response
                    if isinstance(msg, AIMessage) and msg.tool_calls:
                        for tc in msg.tool_calls:
                            tool_calls_log.append(
                                {
                                    "name": tc.get("name", ""),
                                    "args": tc.get("args", {}),
                                    "id": tc.get("id", ""),
                                }
                            )

        # Extract token usage
        token_usage: Dict[str, Any] = {}
        if response.llm_output and "token_usage" in response.llm_output:
            reported_usage = response.llm_output["token_usage"]
            if isinstance(reported_usage, Mapping):
                token_usage = dict(reported_usage)
        elif response.generations:
            for gen_list in response.generations:
                for gen in gen_list:
                    msg = gen.message
                    if hasattr(msg, "usage_metadata") and msg.usage_metadata:
                        token_usage = {
                            "prompt_tokens": msg.usage_metadata.get("input_tokens", 0),
                            "completion_tokens": msg.usage_metadata.get(
                                "output_tokens", 0
                            ),
                            "total_tokens": msg.usage_metadata.get("total_tokens", 0),
                        }

        prompt_tokens = token_usage.get(
            "prompt_tokens", token_usage.get("input_tokens", 0)
        )
        completion_tokens = token_usage.get(
            "completion_tokens", token_usage.get("output_tokens", 0)
        )
        with self._state_lock:
            if type(prompt_tokens) is int and prompt_tokens >= 0:
                self._prompt_tokens += prompt_tokens
            if type(completion_tokens) is int and completion_tokens >= 0:
                self._completion_tokens += completion_tokens

        # Build the log entry — compatible with LLMPlayer._log_llm_call format
        log_entry = {
            "timestamp": datetime.datetime.now().isoformat(),
            "start_time": start_time,
            "battle_tag": self.battle_tag,
            "turn": self.turn,
            "decision_index": self.decision_index,
            "llm_call_in_turn": call_index,
            "llm_call_status": "success",
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "llm_response": llm_response,
            "tool_calls": tool_calls_log if tool_calls_log else None,
            "token_usage": token_usage if token_usage else None,
            "messages_full": messages_log,  # Complete message history for debugging
            "provider_metadata": provider_metadata or None,
        }

        self._write_log(log_entry)

    def on_llm_error(
        self,
        error: BaseException,
        *,
        run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        """Log LLM errors."""
        pending = self._take_pending(run_id)
        call_index = self._next_call_index(failed=True)
        system_prompt, user_prompt, messages_log, start_time = self._prompt_fields(
            pending
        )

        log_entry = {
            "timestamp": datetime.datetime.now().isoformat(),
            "battle_tag": self.battle_tag,
            "turn": self.turn,
            "decision_index": self.decision_index,
            "llm_call_in_turn": call_index,
            "llm_call_status": "error",
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "error": str(error),
            "error_type": type(error).__name__,
            "prompts_text": pending.get("prompts_text"),
            "messages_full": messages_log,
            "invocation_params": pending.get("invocation_params"),
            "start_time": start_time,
        }
        self._write_log(log_entry)

    def on_tool_start(
        self,
        serialized: Dict[str, Any],
        input_str: str,
        *,
        run_id: Any = None,
        parent_run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        """Log tool invocations for full traceability."""
        tool_name = serialized.get("name", kwargs.get("name", "unknown"))

        log_entry = {
            "timestamp": datetime.datetime.now().isoformat(),
            "battle_tag": self.battle_tag,
            "turn": self.turn,
            "decision_index": self.decision_index,
            "tool_call": {
                "tool": tool_name,
                "input": input_str if isinstance(input_str, str) else str(input_str),
            },
        }
        self._write_log(log_entry, file_name="langgraph_tool_callback_log.jsonl")

    def on_tool_end(
        self,
        output: str,
        *,
        run_id: Any = None,
        parent_run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        """Log tool outputs."""
        log_entry = {
            "timestamp": datetime.datetime.now().isoformat(),
            "battle_tag": self.battle_tag,
            "turn": self.turn,
            "decision_index": self.decision_index,
            "tool_result": output if isinstance(output, str) else str(output),
        }
        self._write_log(log_entry, file_name="langgraph_tool_callback_log.jsonl")

    def on_tool_error(
        self,
        error: BaseException,
        *,
        run_id: Any = None,
        parent_run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        """Keep low-level BaseTool errors in the diagnostic callback trace."""

        log_entry = {
            "timestamp": datetime.datetime.now().isoformat(),
            "battle_tag": self.battle_tag,
            "turn": self.turn,
            "decision_index": self.decision_index,
            "tool_error": str(error),
            "error_type": type(error).__name__,
        }
        self._write_log(log_entry, file_name="langgraph_tool_callback_log.jsonl")

    def on_custom_event(
        self,
        name: str,
        data: Any,
        *,
        run_id: Any,
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> None:
        """Durably record the canonical resolution of one proposed tool call."""

        if name != TOOL_RESOLUTION_EVENT_NAME:
            return
        payload = dict(data) if isinstance(data, Mapping) else {"payload": data}
        log_entry = {
            "schema": "pokechamp-langgraph-tool-resolution-v1",
            "timestamp": datetime.datetime.now().isoformat(),
            "battle_tag": self.battle_tag,
            "turn": self.turn,
            "decision_index": self.decision_index,
            "tool_call": {
                "id": payload.get("tool_call_id"),
                "tool": payload.get("tool_name"),
                "args": payload.get("tool_args"),
            },
            "tool_result": payload.get("tool_result"),
            "disposition": payload.get("disposition"),
            "counts_toward_budget": payload.get("counts_toward_budget"),
        }
        self._write_log(log_entry, file_name="langgraph_tool_log.jsonl")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _write_log(
        self, entry: Dict[str, Any], file_name: Optional[str] = None
    ) -> None:
        """Append a JSON log entry to the log file (thread-safe)."""
        fname = file_name or self.log_file_name
        log_path = os.path.join(self.log_dir, fname)
        try:
            with self._lock, _LOG_WRITE_LOCK:
                existed = os.path.exists(log_path)
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(
                        json.dumps(entry, ensure_ascii=False, default=_json_fallback)
                        + "\n"
                    )
                    f.flush()
                    os.fsync(f.fileno())
                if not existed:
                    directory = os.open(
                        self.log_dir,
                        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
                    )
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
        except Exception as exc:
            raise TelemetryWriteError(
                f"Failed to durably append telemetry to {log_path}"
            ) from exc
