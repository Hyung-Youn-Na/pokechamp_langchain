"""Off-mode regression: ``memory_mode=off`` is byte-identical to the baseline.

- ``NullBattleMemoryService`` retrieval yields ``rendered_context == ""``.
- ReAct ``build_context`` prepends ``memory_context``; when it is "" the user
  prompt equals the no-memory baseline exactly.
- ``io_agent`` / ``cot_agent`` never reference ``memory_context`` at all, so
  their prompts are unchanged regardless of mode.
"""

from __future__ import annotations

import copy
import json
import os
from types import SimpleNamespace

import pytest

from .memory_helpers import make_snapshot, write_store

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


# --------------------------------------------------------------------------- #
# Full LangChainPlayer action-path identity
# --------------------------------------------------------------------------- #
class _FakeBackend:
    def __init__(self):
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.temperature = 0.3


class _FakeMove:
    def __init__(self, move_id):
        self.id = move_id
        self.type = None
        self.base_power = 100
        self.accuracy = 100
        self.category = None
        self.priority = 0


class _FakePokemon:
    def __init__(self, species, *, fainted=False):
        self.species = species
        self.fainted = fainted
        self.current_hp_fraction = 1.0
        self.type_1 = None
        self.type_2 = None
        self.level = 100
        self.status = None
        self.boosts = {}
        self.item = None
        self.moves = {}
        self.ability = None
        self._terastallized_type = None


class _FakeBattle:
    def __init__(self):
        self.battle_tag = "battle-off-regression"
        self.turn = 3
        self.format = "gen9ou"
        self.active_pokemon = _FakePokemon("Great Tusk")
        self.opponent_active_pokemon = _FakePokemon("Kingambit")
        self.available_moves = [_FakeMove("earthquake"), _FakeMove("closecombat")]
        self.available_switches = [_FakePokemon("Rotom-Wash")]
        self.team = {"p1": self.active_pokemon, "p2": self.available_switches[0]}
        self.opponent_team = {"o1": self.opponent_active_pokemon}
        self.weather = {}
        self.terrain = None
        self.can_dynamax = False
        self.can_tera = False
        self.force_switch = False
        self.teampreview = False


class _FakeLocalSim:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs

    @staticmethod
    def state_translate(battle):
        return (
            "SYSTEM-STATE",
            "PUBLIC-STATE|turn=3|active=Great Tusk|opponent=Kingambit|",
            "LEGAL-ACTIONS|earthquake|closecombat|switch:Rotom-Wash|",
        )


class _DeterministicGraph:
    def __init__(self, chosen_action, *, parse_mode="json", response_text=None):
        self.chosen_action = dict(chosen_action)
        self.parse_mode = parse_mode
        self.response_text = response_text
        self.trace = []
        self.states = []
        self.messages = []

    def invoke(self, state, config=None):
        from langchain_core.messages import AIMessage
        from langchain_core.outputs import ChatGeneration, LLMResult
        from pokechamp.agents.react_agent import _make_build_context

        self.trace.append("graph.invoke")
        self.states.append(copy.deepcopy(state))
        messages = _make_build_context(max_tool_calls=5)(state)["messages"]
        semantic_messages = [
            {"role": message.type, "content": message.content} for message in messages
        ]
        self.messages.append(semantic_messages)
        response_text = self.response_text
        if response_text is None:
            response_text = json.dumps(self.chosen_action, sort_keys=True)
        callbacks = list((config or {}).get("callbacks", ()))
        for callback in callbacks:
            self.trace.append("llm.start")
            callback.on_llm_start(
                {},
                [messages[1].content],
                run_id="deterministic-run",
                messages=messages,
            )
            self.trace.append("llm.end")
            callback.on_llm_end(
                LLMResult(
                    generations=[
                        [ChatGeneration(message=AIMessage(content=response_text))]
                    ],
                    llm_output={
                        "token_usage": {
                            "prompt_tokens": 17,
                            "completion_tokens": 4,
                            "total_tokens": 21,
                        }
                    },
                ),
                run_id="deterministic-run",
            )
        return {
            **state,
            "chosen_action": dict(self.chosen_action),
            "action_source_response": response_text,
            "action_parse_mode": self.parse_mode,
            "reasoning": "",
            "total_prompt_tokens": 17,
            "total_completion_tokens": 4,
            "llm_call_count": 1,
        }


class _FailingGraph:
    """Emit two completed calls and one provider error before graph failure."""

    def invoke(self, state, config=None):
        from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
        from langchain_core.outputs import ChatGeneration, LLMResult

        callbacks = list((config or {}).get("callbacks", ()))
        messages = [
            SystemMessage(content="Choose one legal action."),
            HumanMessage(content="Public state and legal actions."),
        ]
        for call_index in (1, 2):
            run_id = f"completed-{call_index}"
            for callback in callbacks:
                callback.on_llm_start(
                    {},
                    [messages[1].content],
                    run_id=run_id,
                    messages=messages,
                )
                callback.on_llm_end(
                    LLMResult(
                        generations=[
                            [
                                ChatGeneration(
                                    message=AIMessage(
                                        content="analysis",
                                        response_metadata={
                                            "provider_model": "glm-5.1",
                                            "endpoint_mode": "local_client",
                                        },
                                    )
                                )
                            ]
                        ],
                        llm_output={
                            "token_usage": {
                                "prompt_tokens": 17,
                                "completion_tokens": 4,
                                "total_tokens": 21,
                            }
                        },
                    ),
                    run_id=run_id,
                )
        error = RuntimeError("provider status 500")
        for callback in callbacks:
            callback.on_llm_start(
                {},
                [messages[1].content],
                run_id="failed-3",
                messages=messages,
            )
            callback.on_llm_error(error, run_id="failed-3")
        raise error


def _semantic_prompt_log(path):
    rows = [json.loads(line) for line in path.read_text().splitlines() if line]
    for row in rows:
        row.pop("timestamp", None)
        row.pop("start_time", None)
    return json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _execution_summary(player, graph, order, log_dir):
    return {
        "graph_trace": graph.trace,
        "graph_states": graph.states,
        "graph_messages": graph.messages,
        "selected_action": {
            "id": order.order.id,
            "dynamax": order.dynamax,
            "terastallize": order.terastallize,
        },
        "counters": {
            "llm_calls": player.llm_call_count,
            "json_parse_failures": player.json_parse_failures,
            "action_fallbacks": player.action_fallbacks,
            "graph_invocation_errors": player.graph_invocation_errors,
            "memory_retrieval_attempts": player.memory_retrieval_attempts,
            "memory_retrieval_errors": player.memory_retrieval_errors,
            "memory_telemetry_errors": player.memory_telemetry_errors,
            "prompt_tokens": player.llm.prompt_tokens,
            "completion_tokens": player.llm.completion_tokens,
        },
        "prompt_log": _semantic_prompt_log(log_dir / "langgraph_llm_log.jsonl"),
    }


def _patch_langchain_runtime(monkeypatch):
    import pokechamp.langchain_player as player_module

    def fake_base_init(self, *args, **kwargs):
        self.llm = kwargs["llm_backend"]
        self.llm_call_count = 0
        self.prompt_algo = kwargs.get("prompt_algo", "react")
        self._format = kwargs.get("battle_format", "gen9ou")
        self.log_dir = kwargs.get("log_dir")
        self.ps_client = SimpleNamespace(
            account_configuration=SimpleNamespace(username="off-regression")
        )
        self.use_strat_prompt = False
        self.team_str = ""
        self.strategy_prompt = ""
        self.move_effect = {}
        self.pokemon_move_dict = {}
        self.ability_effect = {}
        self.pokemon_ability_dict = {}
        self.item_effect = {}
        self.pokemon_item_dict = {}
        self.gen = 9
        self._dynamax_disable = True
        self.prompt_translate = None
        self.enable_dynamic_flags = False
        self.enable_dynamic_calcs = False
        self.enable_showdown_oracle = False

    monkeypatch.setattr(player_module.LLMPlayer, "__init__", fake_base_init)
    monkeypatch.setattr(player_module, "LocalSim", _FakeLocalSim)
    monkeypatch.setattr(player_module, "refresh_team_roles", lambda *args: None)
    monkeypatch.setattr(player_module, "update_opp_revealed", lambda *args: None)
    monkeypatch.setattr(
        player_module, "detect_plan_disruption", lambda *args: (False, "")
    )
    monkeypatch.setattr(player_module, "set_battle_context", lambda *args: None)


@pytest.mark.parametrize(
    ("chosen_action", "expected_action", "expected_failures"),
    [
        ({"move": "earthquake"}, "earthquake", 0),
        ({"move": "not-a-legal-move"}, "closecombat", 1),
    ],
)
def test_explicit_off_matches_default_full_react_execution(
    tmp_path, monkeypatch, chosen_action, expected_action, expected_failures
):
    """Default omission and explicit off traverse the exact same action path."""
    from poke_env.player.battle_order import BattleOrder
    from pokechamp.langchain_player import LangChainPlayer

    _patch_langchain_runtime(monkeypatch)

    def run(label, *, explicit_off):
        log_dir = tmp_path / label
        backend = _FakeBackend()
        kwargs = {
            "llm_backend": backend,
            "prompt_algo": "react",
            "battle_format": "gen9ou",
            "log_dir": str(log_dir),
        }
        if explicit_off:
            # This is exactly how ``memory_mode=off`` reaches the player:
            # the runner creates no service and passes ``memory_service=None``.
            kwargs["memory_service"] = None
        player = LangChainPlayer(**kwargs)
        graph = _DeterministicGraph(chosen_action)
        player._get_graph = lambda algorithm: graph
        player.choose_max_damage_move = lambda battle: BattleOrder(
            battle.available_moves[1]
        )
        battle = _FakeBattle()
        order = player._run_langgraph_agent(battle, "react")
        assert player._memory_service is None
        assert player.last_battle_memory_telemetry == {}
        assert not (log_dir / "memory" / "decisions.jsonl").exists()
        return _execution_summary(player, graph, order, log_dir)

    baseline = run("default", explicit_off=False)
    explicit_off = run("explicit-off", explicit_off=True)

    assert explicit_off == baseline
    assert baseline["graph_trace"] == ["graph.invoke", "llm.start", "llm.end"]
    assert len(baseline["graph_states"]) == 1
    assert baseline["graph_states"][0]["memory_context"] == ""
    assert baseline["graph_states"][0]["memory_telemetry"] == {}
    assert baseline["graph_messages"][0][1]["content"] == (
        baseline["graph_states"][0]["state_prompt"]
        + baseline["graph_states"][0]["state_action_prompt"]
        + baseline["graph_states"][0]["constraint_prompt"]
    )
    assert baseline["selected_action"]["id"] == expected_action
    assert baseline["counters"]["json_parse_failures"] == expected_failures
    assert baseline["counters"]["action_fallbacks"] == expected_failures


def test_graph_failure_counts_completed_and_failed_provider_attempts(
    tmp_path, monkeypatch
):
    from poke_env.player.battle_order import BattleOrder
    from pokechamp.langchain_player import LangChainPlayer

    _patch_langchain_runtime(monkeypatch)
    log_dir = tmp_path / "failed-graph"
    player = LangChainPlayer(
        llm_backend=_FakeBackend(),
        prompt_algo="react",
        battle_format="gen9ou",
        log_dir=str(log_dir),
    )
    player._get_graph = lambda algorithm: _FailingGraph()
    player.choose_max_damage_move = lambda battle: BattleOrder(
        battle.available_moves[1]
    )

    order = player._run_langgraph_agent(_FakeBattle(), "react")

    assert order.order.id == "closecombat"
    assert player.llm_call_count == 3
    assert player.in_turn_prompt_tokens == 34
    assert player.in_turn_completion_tokens == 8
    assert player.llm.prompt_tokens == 34
    assert player.llm.completion_tokens == 8
    assert player.graph_invocation_errors == 1
    assert player.json_parse_failures == 1
    assert player.action_fallbacks == 1
    rows = [
        json.loads(line)
        for line in (log_dir / "langgraph_llm_log.jsonl").read_text().splitlines()
    ]
    assert [row["llm_call_in_turn"] for row in rows] == [1, 2, 3]
    assert [row["llm_call_status"] for row in rows] == [
        "success",
        "success",
        "error",
    ]
    assert rows[-1]["error_type"] == "RuntimeError"
    assert rows[-1]["user_prompt"] == "Public state and legal actions."


def test_prose_action_executes_and_records_one_explicit_fallback(tmp_path, monkeypatch):
    from poke_env.player.battle_order import BattleOrder
    from pokechamp.langchain_player import LangChainPlayer
    from pokechamp.memory import TelemetryStore, open_read_only_memory_service

    _patch_langchain_runtime(monkeypatch)
    store = tmp_path / "store"
    telemetry = tmp_path / "telemetry"
    log_dir = tmp_path / "logs"
    write_store(str(store))
    service, _ = open_read_only_memory_service(
        str(store),
        telemetry_dir=str(telemetry),
        model="test",
        prompt_algo="react",
    )
    player = LangChainPlayer(
        llm_backend=_FakeBackend(),
        prompt_algo="react",
        battle_format="gen9ou",
        log_dir=str(log_dir),
        memory_service=service,
    )
    response = "Recommendation:\nUse earthquake now."
    graph = _DeterministicGraph(
        {"move": "earthquake"},
        parse_mode="prose",
        response_text=response,
    )
    player._get_graph = lambda algorithm: graph
    player.choose_max_damage_move = lambda battle: BattleOrder(
        battle.available_moves[1]
    )

    order = player._run_langgraph_agent(_FakeBattle(), "react")

    assert order.order.id == "earthquake"
    assert player.json_parse_failures == 1
    assert player.action_fallbacks == 1
    rows = TelemetryStore(str(telemetry / "decisions.jsonl")).read_all()
    assert len(rows) == 1
    row = rows[0]
    assert row.proposed_action_id is None
    assert row.raw_action is None
    assert row.action_chosen is None
    assert row.actual_action_id == "move:earthquake"
    assert row.parse_valid is False
    assert row.legal is True
    assert row.fallback_used is True
    assert row.fallback_reason == "prose_action_fallback"
    assert row.action_source_response == response
    assert row.action_parse_mode == "prose"
