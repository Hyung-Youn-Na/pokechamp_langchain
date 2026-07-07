"""Off-mode regression: ``memory_mode=off`` is byte-identical to the baseline.

- ``NullBattleMemoryService`` retrieval yields ``rendered_context == ""``.
- ReAct ``build_context`` prepends ``memory_context``; when it is "" the user
  prompt equals the no-memory baseline exactly.
- ``io_agent`` / ``cot_agent`` never reference ``memory_context`` at all, so
  their prompts are unchanged regardless of mode.
"""

from __future__ import annotations

import os

import pytest

from .memory_helpers import make_snapshot

from pokechamp.memory import NullBattleMemoryService


# --------------------------------------------------------------------------- #
# NullBattleMemoryService
# --------------------------------------------------------------------------- #
def test_null_service_renders_empty():
    svc = NullBattleMemoryService()
    ctx = svc.retrieve(make_snapshot())
    assert ctx.rendered_context == ""
    assert ctx.estimated_tokens == 0
    assert ctx.is_empty
    assert ctx.failopen is False


def test_null_service_telemetry_is_inert():
    svc = NullBattleMemoryService()
    svc.per_battle_telemetry_reset()
    svc.per_battle_telemetry_accumulate(svc.retrieve(make_snapshot()))
    assert svc.per_battle_telemetry_summary() == {}
    # record_decision / finalize_battle are no-ops and must not raise.
    svc.record_decision(make_snapshot(), svc.retrieve(make_snapshot()))
    from pokechamp.memory import BattleResult

    svc.finalize_battle(
        BattleResult(
            battle_tag="b",
            battle_format="gen9ou",
            won=True,
            terminal_reason="win",
            turns=20,
            decision_count=20,
        )
    )


def test_null_service_provenance_marks_off():
    assert NullBattleMemoryService().provenance.source == "off"


# --------------------------------------------------------------------------- #
# ReAct build_context byte-identity
# --------------------------------------------------------------------------- #
def test_react_build_context_off_is_byte_identical_to_baseline():
    from pokechamp.agents.react_agent import _make_build_context

    build_context = _make_build_context(max_tool_calls=3)
    base = {
        "state_prompt": "STATE.",
        "state_action_prompt": "ACTIONS.",
        "constraint_prompt": "CONSTRAINT.",
    }
    off = dict(base, memory_context="")  # off / empty retrieval

    base_user = build_context(base)["messages"][1].content
    off_user = build_context(off)["messages"][1].content

    assert off_user == base_user  # "" prepend changes nothing
    assert off_user == "STATE.ACTIONS.CONSTRAINT."


def test_react_build_context_on_prepends_memory_before_state():
    from pokechamp.agents.react_agent import _make_build_context

    build_context = _make_build_context(max_tool_calls=3)
    state = {
        "memory_context": "## Skills\n- hint.\n\n",
        "state_prompt": "STATE.",
        "state_action_prompt": "ACTIONS.",
        "constraint_prompt": "CONSTRAINT.",
    }
    user = build_context(state)["messages"][1].content
    # AgenticSTS order: memory -> state. Memory block first, then baseline.
    assert user.startswith("## Skills\n- hint.\n\n")
    assert user.endswith("STATE.ACTIONS.CONSTRAINT.")


# --------------------------------------------------------------------------- #
# io / cot never touch memory_context (static guarantee)
# --------------------------------------------------------------------------- #
AGENTS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "pokechamp", "agents"
)


@pytest.mark.parametrize("filename", ["io_agent.py", "cot_agent.py"])
def test_io_and_cot_do_not_reference_memory_context(filename):
    with open(os.path.join(AGENTS_DIR, filename)) as fh:
        src = fh.read()
    assert (
        "memory_context" not in src
    ), f"{filename} must not read memory_context — it is not memory-aware"
