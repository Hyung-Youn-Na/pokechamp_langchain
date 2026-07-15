"""
LangChain-based unified LLM backend for PokéChamp.

This module provides a single backend class that supports 50+ LLM providers
through LangChain's ``init_chat_model`` interface, replacing the need for
separate backend files (gpt_player.py, gemini_player.py, etc.).

For **Ollama Cloud** models (e.g. ``ollama/glm-5.1:cloud``), a custom
``OllamaChatModel`` wraps the ``ollama`` Python library. Transport is explicit:
``POKECHAMP_OLLAMA_ENDPOINT_MODE=local_client`` uses the signed-in local daemon
at ``127.0.0.1:11434``; ``direct_api`` uses ``https://ollama.com`` with an API
key. No ``langchain-ollama`` dependency is required.

Usage::

    >>> from pokechamp.langchain_backend import LangChainBackend
    >>> backend = LangChainBackend("openai:gpt-4o")
    >>> player = LLMPlayer(backend="gpt-4o", llm_backend=backend)

    >>> # Ollama Cloud through the local Ollama client
    >>> backend = LangChainBackend("ollama:glm-5.1:cloud")
    >>> player = LLMPlayer(backend="ollama/glm-5.1:cloud", llm_backend=backend)
"""

import json
import logging
import os
import uuid
from typing import Any, Dict, List, Literal, Optional, Sequence, TypeAlias

import ollama
from langchain.chat_models import init_chat_model
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import BaseTool

from pokechamp.ollama_cloud_gate import (
    OLLAMA_DIRECT_API_HOST,
    OLLAMA_LOCAL_CLIENT_HOST,
    cloud_request_timeout_seconds,
    is_ollama_cloud_target,
    ollama_endpoint_mode,
    ollama_cloud_semaphore,
    ollama_provider_model,
)

# ---------------------------------------------------------------------------
# Ollama ChatModel — works with Ollama Cloud *and* local Ollama
# ---------------------------------------------------------------------------


OllamaThink: TypeAlias = bool | Literal["low", "medium", "high", "max"]


def _ollama_client_for_model(model: str) -> ollama.Client:
    """Create an ``ollama.Client`` for the explicitly selected transport.

    ``local_client`` always talks to ``127.0.0.1:11434`` and leaves Cloud
    authentication to the signed-in Ollama daemon. ``direct_api`` requires
    ``OLLAMA_API_KEY`` and talks to ``https://ollama.com``.
    """
    ollama_api_key = os.getenv("OLLAMA_API_KEY", "")
    endpoint_mode = ollama_endpoint_mode()
    if endpoint_mode == "direct_api" and not ollama_api_key:
        raise RuntimeError(f"Ollama direct API model {model!r} requires OLLAMA_API_KEY")
    client_kwargs = (
        {"timeout": cloud_request_timeout_seconds()}
        if is_ollama_cloud_target(model)
        else {}
    )
    if endpoint_mode == "direct_api":
        client = ollama.Client(
            host=OLLAMA_DIRECT_API_HOST,
            headers={"Authorization": "Bearer " + ollama_api_key},
            **client_kwargs,
        )
        print(f"[OllamaChatModel] Direct API mode — model: {model}")
    else:
        client = ollama.Client(host=OLLAMA_LOCAL_CLIENT_HOST, **client_kwargs)
        print(
            "[OllamaChatModel] Local client mode — "
            f"host: {OLLAMA_LOCAL_CLIENT_HOST}, model: {model}"
        )
    return client


def _lc_messages_to_ollama(messages: Sequence[BaseMessage]) -> list:
    """Convert LangChain messages to the ollama chat format.

    Handles tool-calling conversations correctly by preserving
    ``tool_call_id`` references on ``ToolMessage`` and including
    tool call details on ``AIMessage`` when present.
    """
    result: list = []
    for msg in messages:
        if isinstance(msg, SystemMessage):
            result.append({"role": "system", "content": msg.content})
        elif isinstance(msg, HumanMessage):
            result.append({"role": "user", "content": msg.content})
        elif isinstance(msg, AIMessage):
            content = msg.content or ""
            entry: Dict[str, Any] = {"role": "assistant", "content": content}
            # Preserve tool_calls so the Ollama API can correlate them
            # with subsequent ToolMessage responses.
            if msg.tool_calls:
                entry["tool_calls"] = []
                for tc in msg.tool_calls:
                    entry["tool_calls"].append(
                        {
                            "function": {
                                "name": tc.get("name", ""),
                                "arguments": tc.get("args", {}),
                            }
                        }
                    )
            result.append(entry)
        elif isinstance(msg, ToolMessage):
            entry = {"role": "tool", "content": msg.content}
            # Include tool_call_id so the model can match the response
            # to the original tool call.
            if hasattr(msg, "tool_call_id") and msg.tool_call_id:
                entry["tool_call_id"] = msg.tool_call_id
            result.append(entry)
        else:
            result.append({"role": "user", "content": msg.content})
    return result


def _lc_tools_to_ollama(tools: Sequence[BaseTool]) -> list:
    """Convert LangChain tools to the ollama tool-calling format."""
    ollama_tools: list = []
    for tool in tools:
        schema = tool.get_input_schema().schema()
        # Remove 'title' and other unnecessary keys
        properties = schema.get("properties", {})
        required = schema.get("required", [])

        ollama_tools.append(
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": {
                        "type": "object",
                        "properties": properties,
                        "required": required,
                    },
                },
            }
        )
    return ollama_tools


class OllamaChatModel(BaseChatModel):
    """LangChain-compatible chat model backed by the ``ollama`` library.

    Supports both the signed-in local Ollama client and direct Ollama API,
    matching the explicit transport logic of ``OllamaPlayer``.
    Tool calling is supported for models that implement it.
    """

    model: str = "llama3.1"
    temperature: float = 0.7
    num_ctx: int = 8192
    num_predict: int = 8192
    # Native Ollama top-level output format. ``None`` preserves the existing
    # gameplay behavior; the offline JSON author sets this to ``"json"``.
    output_format: Any = None
    # EXP-060: ollama thinking mode. glm-5.1:cloud supports it (verified) —
    # the model reasons over game rules (e.g. Drizzle-before-Swift-Swim) in
    # the thinking phase, producing a better final answer without injecting
    # rules into the prompt. Off by default; toggled on for teampreview only.
    # Ollama 0.31 also accepts effort levels. Keep False as the gameplay
    # default; offline authoring opts into ``max`` on its own model instance.
    think: OllamaThink = False

    class Config:
        arbitrary_types_allowed = True

    @property
    def _llm_type(self) -> str:
        return "ollama"

    def bind_tools(
        self,
        tools: Sequence[BaseTool],
        **kwargs: Any,
    ) -> "OllamaChatModel":
        """Bind tools so they are passed to ``_generate`` via kwargs."""
        return self.bind(tools=list(tools), **kwargs)

    def _generate(
        self,
        messages: List[BaseMessage],
        stop: Optional[List[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        """Invoke the Ollama API and return a LangChain ``ChatResult``."""
        client = _ollama_client_for_model(self.model)
        ollama_messages = _lc_messages_to_ollama(messages)

        # The model instance pins normal gameplay settings. Explicit native
        # Ollama overrides remain available without reinterpreting LangChain's
        # generic per-call defaults and changing existing gameplay behavior.
        request_temperature = self.temperature
        request_num_predict = kwargs.get("num_predict", self.num_predict)
        request_num_ctx = kwargs.get("num_ctx", self.num_ctx)
        request_think = kwargs.get("think", self.think)
        options: Dict[str, Any] = {
            "temperature": request_temperature,
            "num_predict": request_num_predict,
            "num_ctx": request_num_ctx,
        }
        if stop:
            options["stop"] = stop

        # Handle bound tools (from .bind_tools())
        ollama_tools = None
        if "tools" in kwargs and kwargs["tools"]:
            ollama_tools = _lc_tools_to_ollama(kwargs["tools"])

        # LangChain uses OpenAI's response_format spelling. Ollama's native
        # API instead expects top-level ``format="json"`` (or a JSON schema).
        ollama_format = kwargs.get("format", self.output_format)
        response_format = kwargs.get("response_format")
        if (
            ollama_format is not None
            and isinstance(response_format, dict)
            and response_format.get("type") == "json_schema"
        ):
            response_format_type = response_format.get("type")
            if response_format_type == "json_schema":
                json_schema = response_format.get("json_schema", {})
                if isinstance(json_schema, dict):
                    ollama_format = json_schema.get("schema", json_schema)

        chat_kwargs: Dict[str, Any] = {
            "model": ollama_provider_model(self.model),
            "messages": ollama_messages,
            "tools": ollama_tools,
            "options": options,
            "think": request_think,
            "stream": False,
        }
        if ollama_format is not None:
            chat_kwargs["format"] = ollama_format

        with ollama_cloud_semaphore(self.model, label="langchain-sdk"):
            if request_think == "max":
                # Ollama daemon 0.31 accepts the documented maximum effort,
                # but Python client 0.6.0's ChatRequest literal predates that
                # server value and rejects it before transport. Keep the same
                # localhost ``ollama.Client`` and response model while bypassing
                # only the stale request-model validation. The mandatory live
                # author smoke fails closed if this compatibility path drifts.
                raw_payload = {
                    key: value
                    for key, value in chat_kwargs.items()
                    if value is not None
                }
                response = client._request(  # type: ignore[attr-defined]
                    ollama.ChatResponse,
                    "POST",
                    "/api/chat",
                    json=raw_payload,
                    stream=False,
                )
            else:
                response = client.chat(
                    **chat_kwargs,
                )

        # Extract content
        content = ""
        thinking = ""
        tool_calls: List[Dict[str, Any]] = []

        if hasattr(response, "message"):
            if hasattr(response.message, "content"):
                content = response.message.content or ""
            # EXP-064 / problem-01: capture the thinking trace surfaced by
            # OllamaChatModel when think=True, so reasoning is observable.
            # Empty when think=False — pure observability, no behaviour change.
            if hasattr(response.message, "thinking"):
                thinking = response.message.thinking or ""
            # Extract tool calls if present
            if hasattr(response.message, "tool_calls") and response.message.tool_calls:
                for tc in response.message.tool_calls:
                    func = (
                        tc.function
                        if hasattr(tc, "function")
                        else tc.get("function", {})
                    )
                    name = func.name if hasattr(func, "name") else func.get("name", "")
                    args = (
                        func.arguments
                        if hasattr(func, "arguments")
                        else func.get("arguments", {})
                    )
                    tool_calls.append(
                        {
                            "name": name,
                            "args": (
                                args
                                if isinstance(args, dict)
                                else json.loads(args) if isinstance(args, str) else {}
                            ),
                            "id": f"call_{uuid.uuid4().hex[:8]}",
                            "type": "tool_call",
                        }
                    )

        # Build token usage metadata
        usage_metadata: Dict[str, int] = {}
        input_tokens = 0
        output_tokens = 0
        if (
            hasattr(response, "prompt_eval_count")
            and response.prompt_eval_count is not None
        ):
            input_tokens = int(response.prompt_eval_count)
            usage_metadata["input_tokens"] = input_tokens
        if hasattr(response, "eval_count") and response.eval_count is not None:
            output_tokens = int(response.eval_count)
            usage_metadata["output_tokens"] = output_tokens
        if usage_metadata:
            usage_metadata["total_tokens"] = input_tokens + output_tokens

        provider_model = getattr(response, "model", None) or self.model
        response_metadata: Dict[str, Any] = {
            "provider_model": str(provider_model),
            "requested_model": self.model,
            "endpoint_mode": ollama_endpoint_mode(),
            "client_request_path": (
                "ollama_client_raw_request"
                if request_think == "max"
                else "ollama_client_chat"
            ),
            "content": content,
            "thinking": thinking,
            "request_options": {
                "think": request_think,
                "num_ctx": request_num_ctx,
                "num_predict": request_num_predict,
                "format": ollama_format,
            },
        }
        if usage_metadata:
            response_metadata["token_usage"] = dict(usage_metadata)
        for key in ("done", "done_reason"):
            value = getattr(response, key, None)
            if value is not None:
                response_metadata[key] = value
        created_at = getattr(response, "created_at", None)
        if created_at is not None:
            response_metadata["created_at"] = str(created_at)
        durations: Dict[str, int] = {}
        for key in (
            "total_duration",
            "load_duration",
            "prompt_eval_duration",
            "eval_duration",
        ):
            value = getattr(response, key, None)
            if value is not None:
                durations[key] = int(value)
        if durations:
            response_metadata["durations_ns"] = durations
        ai_message = AIMessage(
            content=content,
            tool_calls=tool_calls,
            usage_metadata=usage_metadata if usage_metadata else None,
            # EXP-064 / problem-01: surface the thinking trace on the message so
            # LLMLoggingCallback can log it. Empty dict (not None) when thinking
            # is off — langchain_core requires response_metadata to be a dict.
            response_metadata=response_metadata,
        )

        return ChatResult(generations=[ChatGeneration(message=ai_message)])


# ---------------------------------------------------------------------------
# LangChainBackend — unified backend with Ollama support
# ---------------------------------------------------------------------------


def _is_ollama_spec(model_spec: str) -> bool:
    """Return True if the model spec targets the Ollama provider."""
    return model_spec.startswith("ollama:")


def normalize_model_spec(backend: str) -> str:
    """Normalize documented legacy and LangChain backend spellings."""

    value = str(backend or "").strip()
    if value.startswith(("openai:", "google_genai:", "ollama:", "openrouter:")):
        return value
    if "gpt" in value and not value.startswith("openai/"):
        return f"openai:{value}"
    if "gemini" in value:
        return f"google_genai:{value.removeprefix('google/')}"
    if value.startswith("ollama/"):
        return f"ollama:{value.removeprefix('ollama/')}"
    return f"openrouter:{value}"


class LangChainBackend:
    """Unified LLM backend with transparent Ollama Cloud support.

    Supports any provider that LangChain supports via the
    ``"provider:model"`` naming convention, for example:

    - ``"openai:gpt-4o"``
    - ``"google_genai:gemini-2.5-flash"``
    - ``"ollama:glm-5.1:cloud"``  *(uses OllamaChatModel)*
    - ``"openrouter:anthropic/claude-sonnet-4-5"``

    Ollama models are handled by ``OllamaChatModel``. The AgenticSTS pilot
    explicitly uses ``local_client`` so ``glm-5.1:cloud`` is sent unchanged to
    the signed-in Ollama daemon at ``127.0.0.1:11434``.
    """

    def __init__(
        self,
        model_spec: str,
        temperature: float = 0.3,
        max_tokens: int = 8192,
        think: OllamaThink = False,
        num_ctx: int = 8192,
        ollama_format: Any = None,
        **kwargs,
    ):
        """Initialize with a LangChain model specifier.

        Args:
            model_spec: A ``"provider:model"`` string.  Ollama specs
                (``"ollama:..."``) are routed to ``OllamaChatModel``.
            temperature: Sampling temperature passed to the underlying
                model.  Defaults to 0.3.
            max_tokens: Maximum number of tokens the model may generate.
                Defaults to 8192.
            think: Ollama thinking-mode flag (EXP-060). Exposed at the
                backend level (EXP-060 feedback A1) so a caller can build a
                SEPARATE ``think=True`` backend instance (teampreview) next
                to a ``think=False`` one (in-turn graph), instead of mutating
                a shared ``chat_model.think`` at runtime. No-op for non-Ollama
                providers (LangChain standard models do not expose it).
            num_ctx: Ollama context-window request. Defaults to the existing
                8192-token gameplay setting and is ignored by non-Ollama
                providers.
            ollama_format: Native Ollama top-level ``format`` value. ``None``
                keeps the existing gameplay request unchanged; offline JSON
                authoring uses ``"json"``.
            **kwargs: Extra keyword arguments forwarded to
                ``init_chat_model`` (non-Ollama providers only).
        """
        self.model_spec = model_spec
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.think = think
        self.num_ctx = num_ctx
        self.ollama_format = ollama_format

        if _is_ollama_spec(model_spec):
            # Extract model name after "ollama:" prefix
            model_name = model_spec[len("ollama:") :]
            self.chat_model = OllamaChatModel(
                model=model_name,
                temperature=temperature,
                num_predict=max_tokens,
                num_ctx=num_ctx,
                think=think,
                output_format=ollama_format,
            )
        else:
            # non-Ollama: ``think`` is a no-op (standard models do not expose it)
            self.chat_model = init_chat_model(
                model_spec,
                temperature=temperature,
                max_tokens=max_tokens,
                **kwargs,
            )

        self.completion_tokens = 0
        self.prompt_tokens = 0
        self.last_response_metadata: Dict[str, Any] = {}

    def get_LLM_action(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str = "gpt-4o",
        temperature: float = 0.7,
        json_format: bool = False,
        seed: Optional[int] = None,
        stop: Optional[List[str]] = None,
        max_tokens: int = 200,
        actions=None,
        battle=None,
        ps_client=None,
    ) -> tuple:
        """Call the LLM and return a response tuple.

        Returns the same ``(output_str, json_flag, raw_message)`` tuple as
        ``GPTPlayer.get_LLM_action()``, ensuring drop-in compatibility with
        ``LLMPlayer.get_LLM_action()`` which unpacks exactly these three
        values.

        .. warning::
            ``model`` is IGNORED — this backend always invokes the
            ``chat_model`` pinned at construction. This signature exists only
            for drop-in compatibility with ``LLMPlayer``. To call a DIFFERENT
            model (e.g. a teampreview critic), build a separate
            ``LangChainBackend`` instance instead of passing ``model=``
            (EXP-059 self-criticism trap). A one-shot warning is logged on the
            first non-default ``model`` to surface accidental misuse.
        """
        if model != "gpt-4o" and not getattr(self, "_model_arg_warned", False):
            logging.getLogger(__name__).warning(
                "LangChainBackend.get_LLM_action ignores model=%r and always "
                "uses this backend's own chat_model; pass a SEPARATE "
                "LangChainBackend instance for a different model "
                "(EXP-059 no-op trap).",
                model,
            )
            self._model_arg_warned = True
        if stop is None:
            stop = []

        messages = [
            SystemMessage(content=system_prompt),
            HumanMessage(content=user_prompt),
        ]

        invoke_kwargs = {}
        if temperature is not None:
            invoke_kwargs["temperature"] = temperature
        if max_tokens is not None:
            invoke_kwargs["max_tokens"] = max_tokens
        if seed is not None:
            invoke_kwargs["seed"] = seed
        if stop:
            invoke_kwargs["stop"] = stop

        # Request JSON output when needed.  LangChain models support
        # ``response_format`` via ``.bind()`` for OpenAI-compatible APIs.
        if json_format:
            invoke_kwargs["response_format"] = {"type": "json_object"}

        response = self.chat_model.invoke(messages, **invoke_kwargs)
        output = response.content
        self.last_response_metadata = dict(
            getattr(response, "response_metadata", {}) or {}
        )

        # Track token usage when available
        if hasattr(response, "usage_metadata") and response.usage_metadata:
            self.completion_tokens += response.usage_metadata.get("output_tokens", 0)
            self.prompt_tokens += response.usage_metadata.get("input_tokens", 0)

        return output, json_format, output

    def get_LLM_query(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.7,
        model: str = "gpt-4o",
        json_format: bool = False,
        seed: Optional[int] = None,
        stop: Optional[List[str]] = None,
        max_tokens: int = 200,
    ) -> tuple:
        """Simple LLM query returning ``(message, json_flag)``.

        This mirrors ``GPTPlayer.get_LLM_query()`` for compatibility with
        code paths that use the query interface (e.g. minimax value eval).

        .. warning::
            ``model`` is IGNORED (see ``get_LLM_action``); build a separate
            ``LangChainBackend`` for a different model.
        """
        if model != "gpt-4o" and not getattr(self, "_model_arg_warned", False):
            logging.getLogger(__name__).warning(
                "LangChainBackend.get_LLM_query ignores model=%r; pass a "
                "SEPARATE LangChainBackend instance for a different model.",
                model,
            )
            self._model_arg_warned = True
        if stop is None:
            stop = []

        messages = [
            SystemMessage(content=system_prompt),
            HumanMessage(content=user_prompt),
        ]

        invoke_kwargs = {}
        if temperature is not None:
            invoke_kwargs["temperature"] = temperature
        if max_tokens is not None:
            invoke_kwargs["max_tokens"] = max_tokens
        if seed is not None:
            invoke_kwargs["seed"] = seed
        if stop:
            invoke_kwargs["stop"] = stop

        response = self.chat_model.invoke(messages, **invoke_kwargs)
        self.last_response_metadata = dict(
            getattr(response, "response_metadata", {}) or {}
        )
        message = response.content

        if json_format:
            # Extract first JSON object from response, matching GPTPlayer
            json_start = message.find("{")
            json_end = message.find("}", json_start) + 1
            if json_start >= 0 and json_end > json_start:
                message_json = message[json_start:json_end]
                return message_json, True
            return message, False

        return message, False
