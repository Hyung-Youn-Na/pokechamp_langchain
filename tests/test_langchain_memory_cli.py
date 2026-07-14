"""Fail-closed CLI validation for explicit bounded-memory modes."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "battles" / "local_1v1_langchain.py"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_explicit_memory_mode_requires_store():
    completed = _run("--memory_mode", "shadow")
    assert completed.returncode == 2
    assert "requires --memory_store" in completed.stderr


def test_explicit_memory_mode_rejects_unwired_langgraph_algorithms(tmp_path):
    completed = _run(
        "--memory_mode",
        "read_only",
        "--memory_store",
        str(tmp_path),
        "--player_prompt_algo",
        "io_langchain",
    )
    assert completed.returncode == 2
    assert "supported only by --player_prompt_algo react" in completed.stderr


def test_memory_experience_index_cannot_be_negative():
    completed = _run("--memory_experience_index", "-1")
    assert completed.returncode == 2
    assert "must be non-negative" in completed.stderr
