"""Documented LangChain model specs must not be double-prefixed."""

import pytest

from pokechamp.langchain_backend import normalize_model_spec


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("openai:gpt-4o", "openai:gpt-4o"),
        ("google_genai:gemini-2.5-flash", "google_genai:gemini-2.5-flash"),
        ("ollama:glm-5.1:cloud", "ollama:glm-5.1:cloud"),
        (
            "openrouter:anthropic/claude-sonnet-4-5",
            "openrouter:anthropic/claude-sonnet-4-5",
        ),
        ("gpt-4o", "openai:gpt-4o"),
        ("google/gemini-2.5-flash", "google_genai:gemini-2.5-flash"),
        ("ollama/glm-5.1:cloud", "ollama:glm-5.1:cloud"),
        (
            "anthropic/claude-sonnet-4-5",
            "openrouter:anthropic/claude-sonnet-4-5",
        ),
    ],
)
def test_normalize_model_spec(value, expected):
    assert normalize_model_spec(value) == expected
