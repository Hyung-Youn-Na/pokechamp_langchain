"""Focused tests for the opt-in high-effort durable Ollama author."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage

from pokechamp.langchain_backend import OllamaChatModel
from pokechamp.memory.evolution.authoring import (
    AuthoringError,
    DurableModelAuthor,
    DurableModelReplayJudge,
    DurableResponseStore,
    LangChainJsonTextModel,
    ModelIdentity,
)


def _identity() -> ModelIdentity:
    return ModelIdentity(
        backend="ollama:glm-5.2:cloud",
        model_version="glm-5.2",
        temperature=0.2,
        prompt_hash="a" * 64,
    )


class _CapturingClient:
    def __init__(self) -> None:
        self.request = None

    def _response(self):
        return SimpleNamespace(
            model="glm-5.2",
            created_at="2026-07-15T00:00:00Z",
            done=True,
            done_reason="stop",
            total_duration=1200,
            load_duration=100,
            prompt_eval_duration=300,
            eval_duration=800,
            prompt_eval_count=17,
            eval_count=31,
            message=SimpleNamespace(
                content='{"candidate_skill":null}',
                thinking="Compare the reusable public-state alternatives.",
                tool_calls=[],
            ),
        )

    def _request(self, response_type, method, path, **kwargs):
        assert response_type.__name__ == "ChatResponse"
        assert (method, path, kwargs["stream"]) == ("POST", "/api/chat", False)
        self.request = kwargs["json"]
        return self._response()

    def chat(self, **kwargs):
        raise AssertionError("think=max must bypass the stale client request model")


def test_ollama_high_effort_request_and_telemetry(monkeypatch):
    client = _CapturingClient()
    monkeypatch.setenv("POKECHAMP_OLLAMA_ENDPOINT_MODE", "local_client")
    monkeypatch.setattr(
        "pokechamp.langchain_backend._ollama_client_for_model",
        lambda _model: client,
    )
    model = OllamaChatModel(
        model="glm-5.2:cloud",
        temperature=0.2,
        think="max",
        num_ctx=1_000_000,
        num_predict=32_768,
        output_format="json",
    )

    result = model._generate([HumanMessage(content="author one lesson")])

    assert client.request is not None
    assert client.request["think"] == "max"
    assert client.request["format"] == "json"
    assert client.request["options"] == {
        "temperature": 0.2,
        "num_predict": 32_768,
        "num_ctx": 1_000_000,
    }
    message = result.generations[0].message
    assert message.content == '{"candidate_skill":null}'
    assert message.usage_metadata == {
        "input_tokens": 17,
        "output_tokens": 31,
        "total_tokens": 48,
    }
    assert message.response_metadata == {
        "provider_model": "glm-5.2",
        "requested_model": "glm-5.2:cloud",
        "endpoint_mode": "local_client",
        "client_request_path": "ollama_client_raw_request",
        "content": '{"candidate_skill":null}',
        "thinking": "Compare the reusable public-state alternatives.",
        "request_options": {
            "think": "max",
            "num_ctx": 1_000_000,
            "num_predict": 32_768,
            "format": "json",
        },
        "token_usage": {
            "input_tokens": 17,
            "output_tokens": 31,
            "total_tokens": 48,
        },
        "done": True,
        "done_reason": "stop",
        "created_at": "2026-07-15T00:00:00Z",
        "durations_ns": {
            "total_duration": 1200,
            "load_duration": 100,
            "prompt_eval_duration": 300,
            "eval_duration": 800,
        },
    }


def test_langchain_json_model_exposes_identity_bound_high_effort_profile():
    model = LangChainJsonTextModel(
        _identity(),
        max_tokens=32_768,
        think="max",
        num_ctx=1_000_000,
    )

    assert model.request_identity == {
        "think": "max",
        "num_ctx": 1_000_000,
        "num_predict": 32_768,
        "format": "json",
    }
    assert model._backend.chat_model.think == "max"
    assert model._backend.chat_model.num_ctx == 1_000_000
    assert model._backend.chat_model.num_predict == 32_768
    assert model._backend.chat_model.output_format == "json"


class _MetadataModel:
    def __init__(self, *, num_ctx: int = 1_000_000) -> None:
        self.calls = 0
        self.request_identity = {
            "think": "max",
            "num_ctx": num_ctx,
            "num_predict": 32_768,
            "format": "json",
        }
        self.last_response_metadata = {}

    def invoke_json(self, system_prompt: str, user_prompt: str) -> str:
        self.calls += 1
        raw = '{"candidate_skill":null}'
        self.last_response_metadata = {
            "provider_model": "glm-5.2",
            "requested_model": "glm-5.2:cloud",
            "thinking": "Reusable strategic reasoning",
            "content": raw,
            "token_usage": {
                "input_tokens": 20,
                "output_tokens": 40,
                "total_tokens": 60,
            },
            "durations_ns": {"total_duration": 1234},
        }
        return raw


def test_durable_response_binds_request_profile_and_provider_metadata(tmp_path):
    model = _MetadataModel()
    store = DurableResponseStore(tmp_path / "responses", _identity())

    raw = store.get_or_invoke(
        "author-battle-attempt-1",
        system_prompt="system",
        user_prompt="user",
        model=model,
    )

    assert raw == '{"candidate_skill":null}'
    record = json.loads(
        (tmp_path / "responses/author-battle-attempt-1.json").read_text()
    )
    assert record["request_identity"] == model.request_identity
    assert record["response_metadata"] == model.last_response_metadata
    canonical_metadata = json.dumps(
        record["response_metadata"],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    assert (
        record["response_metadata_sha256"]
        == hashlib.sha256(canonical_metadata).hexdigest()
    )

    changed_profile = _MetadataModel(num_ctx=8192)
    with pytest.raises(AuthoringError, match="identity mismatch"):
        store.get_or_invoke(
            "author-battle-attempt-1",
            system_prompt="system",
            user_prompt="user",
            model=changed_profile,
        )
    assert changed_profile.calls == 0


@pytest.mark.parametrize("component", ["author", "judge"])
def test_cross_backbone_is_fail_closed_unless_explicitly_allowed(tmp_path, component):
    identity = _identity()
    model = _MetadataModel()
    store = DurableResponseStore(tmp_path / component, identity)
    component_type = (
        DurableModelAuthor if component == "author" else DurableModelReplayJudge
    )

    guarded = component_type(
        model=model,
        identity=identity,
        response_store=store,
    )
    with pytest.raises(AuthoringError, match="backbone mismatch"):
        guarded.assert_gameplay_backbone("google_genai:gemini-2.5-pro")

    opted_in = component_type(
        model=model,
        identity=identity,
        response_store=store,
        allow_cross_backbone=True,
    )
    opted_in.assert_gameplay_backbone("google_genai:gemini-2.5-pro")
