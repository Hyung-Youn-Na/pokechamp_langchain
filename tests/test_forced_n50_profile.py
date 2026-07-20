from __future__ import annotations

import sys
from pathlib import Path

import pytest

from pokechamp.memory.evolution.models import ProtectedSplitLedger
from pokechamp.memory.evolution.orchestrator import EvolutionOrchestrator
from pokechamp.memory.forced_diagnostic import _training_offsets
from pokechamp.memory.protocol import (
    ProtocolRuntimeConfig,
    _source_contract_hash,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
AUTHOR_PROMPT_HASH = _source_contract_hash(
    PROJECT_ROOT,
    ("pokechamp/memory/evolution/authoring.py",),
)


def _runtime(**overrides: object) -> ProtocolRuntimeConfig:
    values: dict[str, object] = {
        "project_root": PROJECT_ROOT,
        "script": PROJECT_ROOT / "scripts/battles/local_1v1_langchain.py",
        "python": sys.executable,
        "cwd": PROJECT_ROOT,
        "showdown_dir": PROJECT_ROOT / "pokemon-showdown",
        "author_prompt_hash": AUTHOR_PROMPT_HASH,
    }
    values.update(overrides)
    return ProtocolRuntimeConfig(**values)


def test_n50_training_offsets_repeat_the_explicit_ten_pair_prefix() -> None:
    offsets = _training_offsets(
        pairing_count=30,
        train_battles=50,
        repeat_prefix=10,
    )

    assert offsets == (
        *range(30),
        *range(10),
        *range(10),
    )


def test_training_beyond_one_manifest_pass_requires_repeat_opt_in() -> None:
    assert _training_offsets(
        pairing_count=30,
        train_battles=30,
        repeat_prefix=None,
    ) == tuple(range(30))

    with pytest.raises(
        ValueError,
        match="requires explicit train_repeat_prefix",
    ):
        _training_offsets(
            pairing_count=30,
            train_battles=31,
            repeat_prefix=None,
        )


def test_orchestrator_accepts_an_explicit_s50_horizon_and_checkpoints(
    tmp_path: Path,
) -> None:
    checkpoints = frozenset({10, 20, 30, 40, 50})

    orchestrator = EvolutionOrchestrator(
        tmp_path / "evolution",
        snapshots=object(),  # type: ignore[arg-type]
        runner=object(),  # type: ignore[arg-type]
        updater=object(),  # type: ignore[arg-type]
        protected_ledger=ProtectedSplitLedger(),
        max_experience_index=50,
        checkpoints=checkpoints,
    )

    assert orchestrator.max_experience_index == 50
    assert orchestrator.checkpoints == checkpoints


@pytest.mark.parametrize(
    ("max_experience_index", "checkpoints", "detail"),
    [
        (0, frozenset(), "max_experience_index must be positive"),
        (50, frozenset({0, 10}), "checkpoints must fit"),
        (50, frozenset({10, 51}), "checkpoints must fit"),
        (50, frozenset({True, 10}), "checkpoints must fit"),
    ],
)
def test_orchestrator_rejects_invalid_horizon_checkpoint_contract(
    tmp_path: Path,
    max_experience_index: int,
    checkpoints: frozenset[int],
    detail: str,
) -> None:
    with pytest.raises(ValueError, match=detail):
        EvolutionOrchestrator(
            tmp_path / "evolution",
            snapshots=object(),  # type: ignore[arg-type]
            runner=object(),  # type: ignore[arg-type]
            updater=object(),  # type: ignore[arg-type]
            protected_ledger=ProtectedSplitLedger(),
            max_experience_index=max_experience_index,
            checkpoints=checkpoints,
        )


def test_registered_runtime_rejects_cross_backbone_authoring() -> None:
    with pytest.raises(ValueError, match="exact ollama/glm-5.1:cloud"):
        _runtime(
            author_backend="ollama/glm-5.2:cloud",
            author_model_version="ollama/glm-5.2:cloud",
        )


def test_registered_runtime_rejects_high_author_settings() -> None:
    with pytest.raises(ValueError, match="author generation settings differ"):
        _runtime(
            author_max_tokens=131_072,
            author_num_ctx=1_000_000,
            author_thinking="max",
        )


def test_forced_runtime_accepts_only_the_pinned_glm52_author_profile() -> None:
    runtime = _runtime(
        runtime_profile="forced_diagnostic_v2",
        author_backend="ollama/glm-5.2:cloud",
        author_model_version="ollama/glm-5.2:cloud",
        author_max_tokens=131_072,
        author_num_ctx=1_000_000,
        author_thinking="max",
        ollama_request_timeout_seconds=3600,
        player_max_tokens=131_072,
        player_num_ctx=202_752,
    )

    assert runtime.player_backend == "ollama/glm-5.1:cloud"
    assert runtime.author_backend == "ollama/glm-5.2:cloud"
    assert runtime.to_dict()["runtime_profile"] == "forced_diagnostic_v2"
    assert runtime.to_dict()["author_max_tokens"] == 131_072
    assert runtime.to_dict()["author_num_ctx"] == 1_000_000
    assert runtime.to_dict()["author_thinking"] == "max"
    assert runtime.to_dict()["player_max_tokens"] == 131_072
    assert runtime.to_dict()["player_num_ctx"] == 202_752


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("author_backend", "ollama/glm-5.1:cloud"),
        ("author_model_version", "ollama/glm-5.1:cloud"),
        ("author_max_tokens", 131_071),
        ("author_num_ctx", 999_999),
        ("author_thinking", "high"),
        ("ollama_request_timeout_seconds", 600),
        ("player_max_tokens", 131_071),
        ("player_num_ctx", 202_751),
    ],
)
def test_forced_runtime_rejects_any_author_profile_drift(
    field: str,
    value: object,
) -> None:
    settings: dict[str, object] = {
        "runtime_profile": "forced_diagnostic_v2",
        "author_backend": "ollama/glm-5.2:cloud",
        "author_model_version": "ollama/glm-5.2:cloud",
        "author_max_tokens": 131_072,
        "author_num_ctx": 1_000_000,
        "author_thinking": "max",
        "ollama_request_timeout_seconds": 3600,
        "player_max_tokens": 131_072,
        "player_num_ctx": 202_752,
    }
    settings[field] = value

    with pytest.raises(ValueError, match=r"forced diagnostic requires glm-5\.[12]"):
        _runtime(**settings)
