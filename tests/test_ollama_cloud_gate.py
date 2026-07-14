"""Cross-process and backend integration tests for the Ollama Cloud gate."""

from __future__ import annotations

import fcntl
import multiprocessing
import os
import threading
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage

from pokechamp.langchain_backend import OllamaChatModel, _ollama_client_for_model
from pokechamp.ollama_cloud_gate import (
    OLLAMA_DIRECT_API_HOST,
    OLLAMA_LOCAL_CLIENT_HOST,
    OllamaCloudSemaphoreTimeout,
    cloud_lock_timeout_seconds,
    cloud_max_empty_retries,
    cloud_request_timeout_seconds,
    cloud_retry_delay_seconds,
    is_ollama_cloud_target,
    ollama_endpoint_mode,
    ollama_cloud_semaphore,
    ollama_provider_model,
)
from pokechamp.ollama_player import OllamaPlayer


def _can_acquire(lock_path: str) -> bool:
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    acquired = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            return False
        return True
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _hold_gate(lock_path, entered, release, nested):
    with ollama_cloud_semaphore(
        "glm-5.1:cloud",
        lock_path=lock_path,
        timeout_seconds=5,
    ):
        if nested:
            with ollama_cloud_semaphore(
                "glm-5.1:cloud",
                lock_path=lock_path,
                timeout_seconds=5,
            ) as inner:
                if not inner.reentrant:
                    raise AssertionError("nested gate was not reentrant")
        entered.set()
        if not release.wait(5):
            raise TimeoutError("test release event was not set")


@pytest.mark.parametrize("nested", [False, True])
def test_gate_serializes_processes_and_nested_exit_keeps_outer_lock(
    tmp_path,
    nested,
):
    lock_path = str(tmp_path / "cloud.lock")
    ctx = multiprocessing.get_context("spawn")
    entered = ctx.Event()
    release = ctx.Event()
    process = ctx.Process(
        target=_hold_gate,
        args=(lock_path, entered, release, nested),
    )
    process.start()
    try:
        assert entered.wait(15)
        assert _can_acquire(lock_path) is False
        release.set()
        process.join(15)
        assert process.exitcode == 0
        assert _can_acquire(lock_path) is True
    finally:
        release.set()
        if process.is_alive():
            process.terminate()
        process.join(15)


def test_gate_releases_after_exception(tmp_path):
    lock_path = str(tmp_path / "cloud.lock")

    with pytest.raises(RuntimeError, match="boom"):
        with ollama_cloud_semaphore(
            "glm-5.1:cloud",
            lock_path=lock_path,
            timeout_seconds=1,
        ):
            raise RuntimeError("boom")

    assert _can_acquire(lock_path) is True


def test_same_gate_instance_reentry_is_rejected_without_leaking(tmp_path):
    lock_path = str(tmp_path / "cloud.lock")
    gate = ollama_cloud_semaphore(
        "glm-5.1:cloud",
        lock_path=lock_path,
        timeout_seconds=1,
    )

    with gate:
        with pytest.raises(RuntimeError, match="same OllamaCloudSemaphore"):
            with gate:
                raise AssertionError("reused gate body must not run")
        assert _can_acquire(lock_path) is False

    assert _can_acquire(lock_path) is True


def test_gate_serializes_threads_in_one_process(tmp_path):
    lock_path = str(tmp_path / "cloud.lock")
    first_entered = threading.Event()
    release_first = threading.Event()
    second_entered = threading.Event()
    second_timed_out = threading.Event()
    errors = []

    def first_worker():
        try:
            with ollama_cloud_semaphore(
                "glm-5.1:cloud",
                lock_path=lock_path,
                timeout_seconds=5,
            ):
                first_entered.set()
                if not release_first.wait(5):
                    raise TimeoutError("first worker release timed out")
        except Exception as exc:
            errors.append(exc)

    def second_worker():
        try:
            with ollama_cloud_semaphore(
                "glm-5.1:cloud",
                lock_path=lock_path,
                timeout_seconds=0.1,
            ):
                second_entered.set()
        except OllamaCloudSemaphoreTimeout:
            second_timed_out.set()
        except Exception as exc:
            errors.append(exc)

    first = threading.Thread(target=first_worker)
    second = threading.Thread(target=second_worker)
    first.start()
    assert first_entered.wait(5)
    second.start()
    assert second_timed_out.wait(5)
    assert second_entered.is_set() is False
    release_first.set()
    first.join(5)
    second.join(5)
    assert errors == []


def test_gate_timeout_is_fail_closed(tmp_path):
    lock_path = str(tmp_path / "cloud.lock")
    ctx = multiprocessing.get_context("spawn")
    entered = ctx.Event()
    release = ctx.Event()
    process = ctx.Process(
        target=_hold_gate,
        args=(lock_path, entered, release, False),
    )
    process.start()
    try:
        assert entered.wait(15)
        with pytest.raises(OllamaCloudSemaphoreTimeout):
            with ollama_cloud_semaphore(
                "glm-5.1:cloud",
                lock_path=lock_path,
                timeout_seconds=0.1,
            ):
                raise AssertionError("timed-out gate body must not run")
    finally:
        release.set()
        process.join(15)
        if process.is_alive():
            process.terminate()
            process.join(15)


def test_local_model_bypasses_a_busy_cloud_lock(tmp_path, monkeypatch):
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    lock_path = str(tmp_path / "cloud.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with ollama_cloud_semaphore(
            "llama3.1:8b",
            lock_path=lock_path,
            timeout_seconds=0.1,
        ) as lease:
            assert lease.enabled is False
            assert lease.acquired is False
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@pytest.mark.parametrize(
    ("target", "api_key", "expected"),
    [
        ("ollama:glm-5.1:cloud", "", True),
        ("gemma4:31b-cloud", "", True),
        ("ollama:llama3.1:8b", "", False),
        ("llama3.1:8b", "direct-key", True),
    ],
)
def test_cloud_target_detection(monkeypatch, target, api_key, expected):
    if api_key:
        monkeypatch.setenv("OLLAMA_API_KEY", api_key)
    else:
        monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    assert is_ollama_cloud_target(target) is expected


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("glm-5.1:cloud", "glm-5.1"),
        ("gpt-oss:120b-cloud", "gpt-oss:120b"),
        ("ollama:glm-5.1:cloud", "glm-5.1"),
        ("glm-5.1", "glm-5.1"),
    ],
)
def test_direct_cloud_uses_provider_model_name(monkeypatch, target, expected):
    monkeypatch.setenv("POKECHAMP_OLLAMA_ENDPOINT_MODE", "direct_api")
    monkeypatch.setenv("OLLAMA_API_KEY", "direct-key")
    assert ollama_provider_model(target) == expected


def test_local_proxy_preserves_cloud_tag(monkeypatch):
    monkeypatch.setenv("POKECHAMP_OLLAMA_ENDPOINT_MODE", "local_client")
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    assert ollama_provider_model("glm-5.1:cloud") == "glm-5.1:cloud"


def test_default_retry_and_timeout_configuration(monkeypatch):
    monkeypatch.delenv("POKECHAMP_OLLAMA_CLOUD_LOCK_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("POKECHAMP_OLLAMA_CLOUD_MAX_EMPTY_RETRIES", raising=False)
    monkeypatch.delenv("POKECHAMP_OLLAMA_CLOUD_RETRY_BASE_DELAY_SECONDS", raising=False)
    monkeypatch.delenv("POKECHAMP_OLLAMA_CLOUD_REQUEST_TIMEOUT_SECONDS", raising=False)

    assert cloud_max_empty_retries() == 3
    assert [cloud_retry_delay_seconds(index) for index in (1, 2, 3)] == [
        1.0,
        2.0,
        4.0,
    ]
    assert cloud_request_timeout_seconds() == 600.0
    worst_case_hold = (
        cloud_max_empty_retries() + 1
    ) * cloud_request_timeout_seconds() + sum(
        cloud_retry_delay_seconds(index)
        for index in range(1, cloud_max_empty_retries() + 1)
    )
    assert cloud_lock_timeout_seconds() == 3600.0
    assert cloud_lock_timeout_seconds() > worst_case_hold


def test_langchain_cloud_client_gets_request_timeout(monkeypatch):
    captured = {}

    def build_client(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setenv("OLLAMA_API_KEY", "test-key")
    monkeypatch.setenv("POKECHAMP_OLLAMA_ENDPOINT_MODE", "direct_api")
    monkeypatch.setenv("POKECHAMP_OLLAMA_CLOUD_REQUEST_TIMEOUT_SECONDS", "123")
    monkeypatch.setattr("pokechamp.langchain_backend.ollama.Client", build_client)

    _ollama_client_for_model("glm-5.1:cloud")

    assert captured["host"] == OLLAMA_DIRECT_API_HOST
    assert captured["headers"] == {"Authorization": "Bearer test-key"}
    assert captured["timeout"] == 123.0


def test_langchain_direct_api_requires_key(monkeypatch):
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    monkeypatch.setenv("POKECHAMP_OLLAMA_ENDPOINT_MODE", "direct_api")

    with pytest.raises(RuntimeError, match="requires OLLAMA_API_KEY"):
        _ollama_client_for_model("glm-5.1:cloud")


def test_langchain_local_client_is_explicit_even_when_key_exists(monkeypatch):
    captured = {}

    def build_client(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setenv("OLLAMA_API_KEY", "must-not-route-direct")
    monkeypatch.setenv("POKECHAMP_OLLAMA_ENDPOINT_MODE", "local_client")
    monkeypatch.setattr("pokechamp.langchain_backend.ollama.Client", build_client)

    _ollama_client_for_model("glm-5.1:cloud")

    assert captured == {
        "host": OLLAMA_LOCAL_CLIENT_HOST,
        "timeout": 600.0,
    }
    assert ollama_endpoint_mode() == "local_client"


def test_legacy_cloud_client_gets_request_timeout(monkeypatch):
    captured = {}

    def build_client(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    monkeypatch.setenv("POKECHAMP_OLLAMA_ENDPOINT_MODE", "local_client")
    monkeypatch.setenv("POKECHAMP_OLLAMA_CLOUD_REQUEST_TIMEOUT_SECONDS", "321")
    monkeypatch.setattr("pokechamp.ollama_player.ollama.Client", build_client)

    OllamaPlayer(model="glm-5.1:cloud")

    assert captured["host"] == OLLAMA_LOCAL_CLIENT_HOST
    assert captured["timeout"] == 321.0


class _LockCheckingClient:
    def __init__(self, lock_path):
        self.lock_path = lock_path
        self.saw_locked = False
        self.models = []

    def chat(self, **kwargs):
        self.saw_locked = not _can_acquire(self.lock_path)
        self.models.append(kwargs.get("model"))
        return SimpleNamespace(
            message=SimpleNamespace(content="ok", thinking="", tool_calls=[]),
            prompt_eval_count=1,
            eval_count=1,
        )


def test_langchain_sdk_call_uses_shared_gate(tmp_path, monkeypatch):
    lock_path = str(tmp_path / "cloud.lock")
    monkeypatch.setenv("POKECHAMP_OLLAMA_CLOUD_LOCK_PATH", lock_path)
    monkeypatch.setenv("OLLAMA_API_KEY", "direct-key")
    monkeypatch.setenv("POKECHAMP_OLLAMA_ENDPOINT_MODE", "direct_api")
    client = _LockCheckingClient(lock_path)
    monkeypatch.setattr(
        "pokechamp.langchain_backend._ollama_client_for_model",
        lambda model: client,
    )
    model = OllamaChatModel(model="glm-5.1:cloud")

    result = model._generate([HumanMessage(content="hello")])

    assert result.generations[0].message.content == "ok"
    assert client.saw_locked is True
    assert client.models == ["glm-5.1"]


def test_legacy_sdk_call_uses_shared_gate(tmp_path, monkeypatch):
    lock_path = str(tmp_path / "cloud.lock")
    monkeypatch.setenv("POKECHAMP_OLLAMA_CLOUD_LOCK_PATH", lock_path)
    monkeypatch.setenv("OLLAMA_API_KEY", "direct-key")
    monkeypatch.setenv("POKECHAMP_OLLAMA_ENDPOINT_MODE", "direct_api")
    client = _LockCheckingClient(lock_path)
    player = OllamaPlayer.__new__(OllamaPlayer)
    player.model = "glm-5.1:cloud"
    player.client = client
    player.temperature = 0.7
    player.context_window = 8192
    player.max_tokens = 8192
    player.prompt_tokens = 0
    player.completion_tokens = 0

    response, _, _ = player.get_LLM_action(
        "system",
        "user",
        "glm-5.1:cloud",
        json_format=False,
    )

    assert response == "ok"
    assert client.saw_locked is True
    assert client.models == ["glm-5.1"]
