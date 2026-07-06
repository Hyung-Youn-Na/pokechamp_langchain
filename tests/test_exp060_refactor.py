"""Unit tests for the EXP-060 feedback refactors (langgraph_refactor brief).

Covers:
- A1: preview/turn backend instance separation (think-flag isolation) —
  the shared ``chat_model.think`` mutation is gone; a separate think=True
  instance is built for teampreview.
- A2: ``get_LLM_action``'s ``model=`` argument is ignored → warns instead of
  silently no-op'ing; the critic is a separate ``LangChainBackend`` instance
  that actually invokes its own chat_model (EXP-059 self-criticism trap).
- A3: ``_preview_trace_extra`` surfaces which backend/model/think ran, so a
  no-op flag is visible from the log alone.

These tests never touch the network: ``LangChainBackend`` is constructed
(OllamaChatModel only creates a client inside ``_generate``, not in
``__init__``) and then its ``chat_model`` is replaced with a MagicMock.
"""

from __future__ import annotations

import inspect
import logging
from unittest.mock import MagicMock

import pytest

from pokechamp.langchain_backend import LangChainBackend
from pokechamp.langchain_player import LangChainPlayer, _fold_usage

BE_LOGGER = "pokechamp.langchain_backend"


def _stub_backend(spec: str = "ollama:glm-5.1:cloud", think: bool = False):
    """A LangChainBackend whose chat_model.invoke is a MagicMock (no network).

    Always constructed via the Ollama path (no network/auth in ``__init__``),
    then ``model_spec`` / ``chat_model.model`` are overridden to the requested
    spec so trace/log assertions can pretend it is any provider.
    """
    b = LangChainBackend("ollama:glm-5.1:cloud", temperature=0.3, max_tokens=8192, think=think)
    b.model_spec = spec
    model_name = spec.split(":", 1)[1] if spec.startswith("ollama:") else spec
    fake_cm = MagicMock()
    fake_cm.model = model_name
    fake_resp = MagicMock()
    fake_resp.content = "ok"
    fake_resp.usage_metadata = None
    fake_cm.invoke.return_value = fake_resp
    b.chat_model = fake_cm
    return b


# ---------------------------------------------------------------------------
# A1: think-flag isolation across separate backend instances
# ---------------------------------------------------------------------------


def test_backends_with_different_think_are_distinct_instances():
    """EXP-060 feedback A1: think=True/False must live on separate chat_model
    objects, so a preview (think=True) call can never leak into an in-turn
    (think=False) call."""
    turn = LangChainBackend("ollama:glm-5.1:cloud", temperature=0.3, max_tokens=8192)
    preview = LangChainBackend(
        "ollama:glm-5.1:cloud", temperature=0.3, max_tokens=8192, think=True
    )
    assert turn.think is False
    assert preview.think is True
    assert turn.chat_model.think is False
    assert preview.chat_model.think is True
    assert turn.chat_model is not preview.chat_model
    # Mutating the preview backend must NOT change the turn backend — this is
    # precisely the leakage the refactor removes.
    preview.chat_model.think = False
    assert turn.chat_model.think is False
    assert preview.chat_model.think is False


def test_backend_init_exposes_think_kwarg():
    """The think kwarg must be part of the public constructor signature."""
    sig = inspect.signature(LangChainBackend.__init__)
    assert "think" in sig.parameters
    assert sig.parameters["think"].default is False


# ---------------------------------------------------------------------------
# A2: model= ignored → warns (not silent no-op)
# ---------------------------------------------------------------------------


def test_get_llm_action_warns_when_model_arg_passed(caplog):
    """EXP-060 feedback A2: passing model= must surface a warning, not a
    silent no-op (the EXP-059 trap)."""
    b = _stub_backend()
    with caplog.at_level(logging.WARNING, logger=BE_LOGGER):
        b.get_LLM_action(system_prompt="s", user_prompt="u", model="gemini-2.5-pro")
    assert any("ignores model=" in r.message for r in caplog.records)


def test_get_llm_action_no_warning_for_default_sentinel(caplog):
    """Omitting model= (default sentinel) must NOT warn."""
    b = _stub_backend()
    with caplog.at_level(logging.WARNING, logger=BE_LOGGER):
        b.get_LLM_action(system_prompt="s", user_prompt="u")
    assert not any("ignores model=" in r.message for r in caplog.records)


def test_get_llm_action_warns_only_once_per_backend(caplog):
    """The warning fires once per backend instance to avoid log spam."""
    b = _stub_backend()
    with caplog.at_level(logging.WARNING, logger=BE_LOGGER):
        b.get_LLM_action(system_prompt="s", user_prompt="u", model="x")
        b.get_LLM_action(system_prompt="s", user_prompt="u", model="y")
    warnings = [r for r in caplog.records if "ignores model=" in r.message]
    assert len(warnings) == 1


def test_critic_backend_invokes_its_own_chat_model():
    """EXP-060 feedback A2: a critic built as a separate LangChainBackend
    instance must call ITS chat_model, never the player's. (EXP-059 had the
    critic no-op onto the player model via the ignored model= arg.)"""
    player_be = _stub_backend("ollama:glm-5.1:cloud")
    critic_be = _stub_backend("openai:gpt-4o")
    critic_be.get_LLM_action(system_prompt="s", user_prompt="u")
    assert critic_be.chat_model.invoke.called
    assert not player_be.chat_model.invoke.called


# ---------------------------------------------------------------------------
# A1: token-usage folding (preview/critic → player backend counters)
# ---------------------------------------------------------------------------


def test_fold_usage_accumulates_and_resets():
    main = MagicMock(completion_tokens=100, prompt_tokens=200)
    aux = MagicMock(completion_tokens=30, prompt_tokens=40)
    _fold_usage(main, aux)
    assert main.completion_tokens == 130
    assert main.prompt_tokens == 240
    assert aux.completion_tokens == 0
    assert aux.prompt_tokens == 0


def test_fold_usage_noop_without_counters():
    """A backend lacking token counters must not crash the fold."""
    main = MagicMock(spec=[])  # no completion_tokens attribute
    aux = MagicMock(completion_tokens=5, prompt_tokens=5)
    _fold_usage(main, aux)  # must not raise


# ---------------------------------------------------------------------------
# A3: preview trace fields
# ---------------------------------------------------------------------------


def test_preview_trace_extra_fields():
    """EXP-060 feedback A3: _preview_trace_extra surfaces preview/turn
    backend, model, think, and critic info so a no-op flag is detectable from
    the log alone."""
    player = LangChainPlayer.__new__(LangChainPlayer)
    player.llm = _stub_backend("ollama:glm-5.1:cloud")  # think=False
    player.preview_llm = _stub_backend("ollama:glm-5.1:cloud", think=True)
    player._critic_backend = None
    extra = player._preview_trace_extra(critic_info=None)
    assert extra["preview_think"] is True
    assert extra["turn_think"] is False
    assert extra["critic_enabled"] is False
    assert extra["critic_backend"] is None
    assert extra["preview_model"] == "glm-5.1:cloud"
    assert extra["turn_model"] == "glm-5.1:cloud"


def test_preview_trace_extra_when_preview_llm_missing():
    """When the preview backend could not be built, trace falls back to the
    player backend (preview_think reflects the fallback, not a crash)."""
    player = LangChainPlayer.__new__(LangChainPlayer)
    player.llm = _stub_backend("ollama:glm-5.1:cloud")
    player.preview_llm = None
    player._critic_backend = _stub_backend("openai:gpt-4o")
    extra = player._preview_trace_extra(critic_info={"consistent": True})
    assert extra["critic_enabled"] is True
    assert extra["critic_backend"] == "openai:gpt-4o"
    # preview falls back to self.llm (think=False)
    assert extra["preview_think"] is False
