"""Tests for EXP-075 bounded teampreview empty-response retry."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from pokechamp.langchain_backend import LangChainBackend
from pokechamp.langchain_player import LangChainPlayer
from pokechamp.ollama_cloud_gate import OllamaCloudSemaphoreTimeout
from pokechamp.ollama_player import OllamaPlayer


VALID_PREVIEW = (
    '{"team_order":"123456","my_plan":"pressure",' '"opp_win_condition":"setup"}'
)


@pytest.fixture(autouse=True)
def _cloud_retry_config(monkeypatch, tmp_path):
    monkeypatch.setenv(
        "POKECHAMP_OLLAMA_CLOUD_LOCK_PATH",
        str(tmp_path / "cloud.lock"),
    )
    monkeypatch.setenv("POKECHAMP_OLLAMA_CLOUD_LOCK_TIMEOUT_SECONDS", "5")
    monkeypatch.setenv("POKECHAMP_OLLAMA_CLOUD_MAX_EMPTY_RETRIES", "3")
    monkeypatch.setenv("POKECHAMP_OLLAMA_CLOUD_RETRY_BASE_DELAY_SECONDS", "0")


class _FakeBackend:
    def __init__(
        self,
        responses,
        usages=None,
        model_spec="ollama:glm-5.1:cloud",
    ):
        self.responses = list(responses)
        self.usages = list(usages or [(0, 0)] * len(self.responses))
        self.model_spec = model_spec
        self.calls = []
        self.prompt_tokens = 0
        self.completion_tokens = 0

    def get_LLM_action(self, **kwargs):
        self.calls.append(dict(kwargs))
        index = len(self.calls) - 1
        prompt_tokens, completion_tokens = self.usages[index]
        self.prompt_tokens += prompt_tokens
        self.completion_tokens += completion_tokens
        response = self.responses[index]
        if isinstance(response, BaseException):
            raise response
        return response, False, response


class _FakeLegacyOllamaBackend(_FakeBackend, OllamaPlayer):
    pass


def _player():
    player = LangChainPlayer.__new__(LangChainPlayer)
    player._max_tokens = 65536
    player.llm = SimpleNamespace(prompt_tokens=200, completion_tokens=100)
    return player


def _invoke(responses, usages=None):
    player = _player()
    backend = _FakeBackend(responses, usages=usages)
    retry_info = player._new_preview_retry_info()
    response = player._invoke_preview_with_empty_retry(
        backend,
        "same preview prompt",
        retry_info,
    )
    return player, backend, response, retry_info


def _preview_player(tmp_path, responses):
    player = _player()
    player.enable_llm_lead_selection = True
    player.preview_llm = _FakeBackend(responses)
    player._critic_backend = None
    player._battle_memory = {}
    player._own_pack_latest = None
    player._preview_status_by_battle = {}
    player._preview_retry_by_battle = {}
    player.log_dir = str(tmp_path)
    player.random_teampreview = lambda battle: "/team 654321"
    player._format_lead_selection_data = lambda own, opp: {}
    player._create_lead_selection_prompt = lambda data: "preview prompt"
    player._preview_trace_extra = lambda critic: {}
    player._run_preview_critic = lambda *args: None
    return player


def _battle():
    own = {str(index): SimpleNamespace(species=f"Own{index}") for index in range(1, 7)}
    opponent = [SimpleNamespace(species=f"Opponent{index}") for index in range(1, 7)]
    return SimpleNamespace(
        battle_tag="battle-1",
        team=own,
        _teampreview_opponent_team=opponent,
    )


def _run_teampreview(player):
    with (
        patch("pokechamp.langchain_player.refresh_own_team_roles"),
        patch("pokechamp.langchain_player.refresh_team_roles"),
        patch("pokechamp.langchain_player.predict_opp_leads", return_value=[]),
        patch("pokechamp.langchain_player.gather_preview_strategy", return_value={}),
    ):
        return player.teampreview(_battle())


def test_nonempty_preview_response_is_not_retried():
    _, backend, response, retry = _invoke([VALID_PREVIEW])

    assert response == VALID_PREVIEW
    assert len(backend.calls) == 1
    assert retry["first_response_empty"] is False
    assert retry["retry_attempted"] is False
    assert retry["retry_count"] == 0
    assert retry["retry_success"] is None
    assert retry["attempt_count"] == 1
    assert retry["cloud_gate_acquired"] is True


def test_empty_preview_response_retries_the_identical_request_once():
    _, backend, response, retry = _invoke(["", VALID_PREVIEW])

    assert response == VALID_PREVIEW
    assert len(backend.calls) == 2
    assert backend.calls[0] == backend.calls[1]
    assert backend.calls[0] == {
        "system_prompt": LangChainPlayer._PREVIEW_SYSTEM_PROMPT,
        "user_prompt": "same preview prompt",
        "temperature": 0.3,
        "max_tokens": 8192,
    }
    assert retry["first_response_empty"] is True
    assert retry["retry_attempted"] is True
    assert retry["retry_count"] == 1
    assert retry["retry_success"] is True
    assert retry["attempt_count"] == 2
    assert retry["retry_exhausted"] is False


@pytest.mark.parametrize("empty", [None, "", "  \n\t"])
def test_absent_or_whitespace_preview_response_is_empty(empty):
    _, backend, response, retry = _invoke([empty, VALID_PREVIEW])

    assert response == VALID_PREVIEW
    assert len(backend.calls) == 2
    assert retry["first_response_empty"] is True
    assert retry["retry_success"] is True


def test_empty_preview_responses_stop_at_configured_retry_limit():
    _, backend, response, retry = _invoke(["", "  ", "", "\n"])

    assert response == "\n"
    assert len(backend.calls) == 4
    assert retry["retry_count"] == 3
    assert retry["retry_success"] is False
    assert retry["attempt_count"] == 4
    assert retry["empty_response_count"] == 4
    assert retry["retry_exhausted"] is True


def test_nonempty_malformed_preview_response_is_not_retried():
    malformed = "I cannot produce the requested JSON"
    _, backend, response, retry = _invoke([malformed])

    assert response == malformed
    assert len(backend.calls) == 1
    assert retry["first_response_empty"] is False
    assert retry["retry_attempted"] is False


@pytest.mark.parametrize(
    "model_spec",
    ["openai:gpt-4o", "google_genai:gemini-2.5-flash", "ollama:llama3.1"],
)
def test_empty_response_is_not_retried_outside_ollama_cloud(
    monkeypatch,
    model_spec,
):
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    player = _player()
    backend = _FakeBackend(["", VALID_PREVIEW], model_spec=model_spec)
    retry_info = player._new_preview_retry_info()

    response = player._invoke_preview_with_empty_retry(
        backend,
        "same preview prompt",
        retry_info,
    )

    assert response == ""
    assert len(backend.calls) == 1
    assert retry_info["first_response_empty"] is True
    assert retry_info["retry_attempted"] is False


def test_ollama_api_key_does_not_gate_non_ollama_preview(monkeypatch):
    monkeypatch.setenv("OLLAMA_API_KEY", "test-key")
    player = _player()
    backend = _FakeBackend(
        ["", VALID_PREVIEW],
        model_spec="openai:gpt-4o",
    )
    retry_info = player._new_preview_retry_info()

    response = player._invoke_preview_with_empty_retry(
        backend,
        "same preview prompt",
        retry_info,
    )

    assert response == ""
    assert len(backend.calls) == 1
    assert retry_info["cloud_gate_enabled"] is False
    assert retry_info["cloud_gate_acquired"] is False


def test_legacy_ollama_backend_without_model_spec_uses_cloud_gate():
    player = _player()
    backend = _FakeLegacyOllamaBackend(["", VALID_PREVIEW])
    del backend.model_spec
    backend.model = "glm-5.1:cloud"
    retry_info = player._new_preview_retry_info()

    response = player._invoke_preview_with_empty_retry(
        backend,
        "same preview prompt",
        retry_info,
    )

    assert response == VALID_PREVIEW
    assert len(backend.calls) == 2
    assert retry_info["cloud_gate_enabled"] is True
    assert retry_info["cloud_gate_acquired"] is True


def test_model_only_non_ollama_backend_is_not_gated_by_ollama_key(monkeypatch):
    monkeypatch.setenv("OLLAMA_API_KEY", "test-key")
    player = _player()
    backend = _FakeBackend(["", VALID_PREVIEW], model_spec="")
    backend.model = "some-provider-model"
    retry_info = player._new_preview_retry_info()

    response = player._invoke_preview_with_empty_retry(
        backend,
        "same preview prompt",
        retry_info,
    )

    assert response == ""
    assert len(backend.calls) == 1
    assert retry_info["cloud_gate_enabled"] is False


def test_direct_ollama_cloud_route_retries_without_cloud_model_tag(monkeypatch):
    monkeypatch.setenv("OLLAMA_API_KEY", "test-key")
    player = _player()
    backend = _FakeBackend(
        ["", VALID_PREVIEW],
        model_spec="ollama:llama3.1",
    )
    retry_info = player._new_preview_retry_info()

    response = player._invoke_preview_with_empty_retry(
        backend,
        "same preview prompt",
        retry_info,
    )

    assert response == VALID_PREVIEW
    assert len(backend.calls) == 2
    assert retry_info["retry_success"] is True


def test_retry_nonempty_malformed_response_is_transport_success():
    malformed = "not JSON"
    _, backend, response, retry = _invoke(["", malformed])

    assert response == malformed
    assert len(backend.calls) == 2
    assert retry["retry_success"] is True
    assert LangChainPlayer._parse_preview_response(response, 6)[0] is None


def test_exception_is_not_retried():
    player = _player()
    backend = _FakeBackend([RuntimeError("cloud unavailable")])
    retry_info = player._new_preview_retry_info()

    with pytest.raises(RuntimeError, match="cloud unavailable"):
        player._invoke_preview_with_empty_retry(
            backend,
            "same preview prompt",
            retry_info,
        )

    assert len(backend.calls) == 1
    assert retry_info["retry_attempted"] is False


def test_exception_on_retry_records_failed_bounded_attempt():
    player = _player()
    backend = _FakeBackend(["", RuntimeError("cloud unavailable")])
    retry_info = player._new_preview_retry_info()

    with pytest.raises(RuntimeError, match="cloud unavailable"):
        player._invoke_preview_with_empty_retry(
            backend,
            "same preview prompt",
            retry_info,
        )

    assert len(backend.calls) == 2
    assert retry_info["first_response_empty"] is True
    assert retry_info["retry_attempted"] is True
    assert retry_info["retry_count"] == 1
    assert retry_info["retry_success"] is False
    assert retry_info["attempt_count"] == 2


def test_both_retry_attempts_are_included_in_token_accounting_once():
    player, backend, response, retry_info = _invoke(
        ["", VALID_PREVIEW],
        usages=[(3, 4), (5, 6)],
    )

    assert response == VALID_PREVIEW
    assert player.llm.prompt_tokens == 208
    assert player.llm.completion_tokens == 110
    assert backend.prompt_tokens == 0
    assert backend.completion_tokens == 0
    assert retry_info["attempt_usage"] == [
        {
            "attempt": 1,
            "prompt_tokens": 3,
            "completion_tokens": 4,
            "response_empty": True,
            "error_type": None,
            "provider_model": None,
            "endpoint_mode": None,
        },
        {
            "attempt": 2,
            "prompt_tokens": 5,
            "completion_tokens": 6,
            "response_empty": False,
            "error_type": None,
            "provider_model": None,
            "endpoint_mode": None,
        },
    ]


def test_main_backend_fallback_keeps_retry_tokens_without_self_folding():
    player = _player()
    backend = _FakeBackend(
        ["", VALID_PREVIEW],
        usages=[(3, 4), (5, 6)],
    )
    player.llm = backend
    retry_info = player._new_preview_retry_info()

    response = player._invoke_preview_with_empty_retry(
        backend,
        "same preview prompt",
        retry_info,
    )

    assert response == VALID_PREVIEW
    assert backend.prompt_tokens == 8
    assert backend.completion_tokens == 10


def test_retry_exception_still_folds_both_attempt_token_usage():
    player = _player()
    backend = _FakeBackend(
        ["", RuntimeError("cloud unavailable")],
        usages=[(3, 4), (5, 6)],
    )
    retry_info = player._new_preview_retry_info()

    with pytest.raises(RuntimeError, match="cloud unavailable"):
        player._invoke_preview_with_empty_retry(
            backend,
            "same preview prompt",
            retry_info,
        )

    assert player.llm.prompt_tokens == 208
    assert player.llm.completion_tokens == 110
    assert backend.prompt_tokens == 0
    assert backend.completion_tokens == 0
    assert retry_info["attempt_usage"][-1] == {
        "attempt": 2,
        "prompt_tokens": 5,
        "completion_tokens": 6,
        "response_empty": None,
        "error_type": "RuntimeError",
    }


def test_three_attempts_are_included_in_token_accounting_once():
    player, backend, response, retry_info = _invoke(
        ["", " ", VALID_PREVIEW],
        usages=[(3, 4), (5, 6), (7, 8)],
    )

    assert response == VALID_PREVIEW
    assert retry_info["attempt_count"] == 3
    assert retry_info["retry_count"] == 2
    assert player.llm.prompt_tokens == 215
    assert player.llm.completion_tokens == 118
    assert backend.prompt_tokens == 0
    assert backend.completion_tokens == 0


def test_gate_timeout_is_recorded_before_context_enter(monkeypatch):
    class _TimeoutGate:
        lease = SimpleNamespace(
            enabled=True,
            acquired=False,
            wait_seconds=2.5,
            hold_seconds=0.0,
            timeout_seconds=2.5,
        )

        def __enter__(self):
            raise OllamaCloudSemaphoreTimeout("busy")

        def __exit__(self, *exc):
            raise AssertionError("failed enter must not call exit")

    monkeypatch.setattr(
        "pokechamp.langchain_player.ollama_cloud_semaphore",
        lambda *args, **kwargs: _TimeoutGate(),
    )
    player = _player()
    backend = _FakeBackend([VALID_PREVIEW])
    retry_info = player._new_preview_retry_info()

    with pytest.raises(OllamaCloudSemaphoreTimeout, match="busy"):
        player._invoke_preview_with_empty_retry(
            backend,
            "same preview prompt",
            retry_info,
        )

    assert len(backend.calls) == 0
    assert retry_info["cloud_gate_timed_out"] is True
    assert retry_info["cloud_gate_enabled"] is True
    assert retry_info["cloud_gate_acquired"] is False
    assert retry_info["cloud_gate_wait_seconds"] == 2.5
    assert retry_info["cloud_gate_timeout_seconds"] == 2.5


def test_preview_retry_fields_are_logged_and_kept_without_log_file(tmp_path):
    retry_info = LangChainPlayer._new_preview_retry_info()
    retry_info.update(
        {
            "first_response_empty": True,
            "retry_attempted": True,
            "retry_count": 2,
            "retry_success": True,
            "attempt_count": 3,
        }
    )
    battle = SimpleNamespace(battle_tag="battle-1")
    player = SimpleNamespace(
        _preview_status_by_battle={},
        _preview_retry_by_battle={},
        log_dir=str(tmp_path),
    )

    LangChainPlayer._log_preview(
        player,
        battle,
        status="llm_ok",
        response=VALID_PREVIEW,
        extra=retry_info,
    )

    record = json.loads((tmp_path / "preview_llm_log.jsonl").read_text())
    assert record["status"] == "llm_ok"
    assert record["first_response_empty"] is True
    assert record["retry_count"] == 2
    assert record["retry_success"] is True
    assert player._preview_retry_by_battle["battle-1"] == retry_info

    player.log_dir = None
    second = SimpleNamespace(battle_tag="battle-2")
    LangChainPlayer._log_preview(
        player,
        second,
        status="parse_fail_fallback",
        extra={**retry_info, "retry_success": False},
    )
    assert player._preview_retry_by_battle["battle-2"]["retry_success"] is False


def test_teampreview_empty_then_valid_keeps_llm_ok_status(tmp_path):
    player = _preview_player(tmp_path, ["", VALID_PREVIEW])

    order = _run_teampreview(player)

    assert order == "/team 123456"
    assert len(player.preview_llm.calls) == 2
    assert player._preview_status_by_battle["battle-1"] == "llm_ok"
    assert player._preview_retry_by_battle["battle-1"]["retry_success"] is True


def test_teampreview_all_empty_responses_preserve_random_fallback(tmp_path):
    player = _preview_player(tmp_path, ["", "", "", ""])

    order = _run_teampreview(player)

    assert order == "/team 654321"
    assert len(player.preview_llm.calls) == 4
    assert player._preview_status_by_battle["battle-1"] == "parse_fail_fallback"
    assert player._preview_retry_by_battle["battle-1"]["retry_success"] is False


def test_preview_holds_one_outer_gate_across_multiple_retries(monkeypatch):
    events = []

    class _Lease:
        enabled = True
        acquired = True
        wait_seconds = 0.25
        hold_seconds = 0.0
        timeout_seconds = 5.0

    class _RecordingGate:
        lease = _Lease()

        def __enter__(self):
            events.append("enter")
            return self.lease

        def __exit__(self, *exc):
            events.append("exit")

    class _RecordingBackend(_FakeBackend):
        def get_LLM_action(self, **kwargs):
            events.append("call")
            return super().get_LLM_action(**kwargs)

    monkeypatch.setattr(
        "pokechamp.langchain_player.ollama_cloud_semaphore",
        lambda *args, **kwargs: _RecordingGate(),
    )
    player = _player()
    backend = _RecordingBackend(["", " ", VALID_PREVIEW])
    retry_info = player._new_preview_retry_info()

    response = player._invoke_preview_with_empty_retry(
        backend,
        "same preview prompt",
        retry_info,
    )

    assert response == VALID_PREVIEW
    assert events == ["enter", "call", "call", "call", "exit"]
    assert retry_info["retry_count"] == 2
    assert retry_info["attempt_count"] == 3
    assert retry_info["retry_success"] is True


def test_preview_outer_gate_is_reentrant_with_real_langchain_backend(monkeypatch):
    responses = ["", " ", VALID_PREVIEW]

    class _Client:
        calls = 0

        def chat(self, **kwargs):
            content = responses[self.calls]
            self.calls += 1
            return SimpleNamespace(
                message=SimpleNamespace(
                    content=content,
                    thinking="",
                    tool_calls=[],
                ),
                prompt_eval_count=1,
                eval_count=1,
            )

    client = _Client()
    monkeypatch.setattr(
        "pokechamp.langchain_backend._ollama_client_for_model",
        lambda model: client,
    )
    player = _player()
    backend = LangChainBackend(
        "ollama:glm-5.1:cloud",
        temperature=0.3,
        max_tokens=8192,
        think=True,
    )
    retry_info = player._new_preview_retry_info()

    response = player._invoke_preview_with_empty_retry(
        backend,
        "same preview prompt",
        retry_info,
    )

    assert response == VALID_PREVIEW
    assert client.calls == 3
    assert retry_info["retry_count"] == 2
    assert retry_info["retry_success"] is True
