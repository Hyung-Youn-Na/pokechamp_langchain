"""LangChain-powered battle player using LangGraph agent workflows.

This module provides ``LangChainPlayer``, which inherits from the
existing ``LLMPlayer`` and overrides ``choose_move()`` to route new
prompt algorithms (``react``, ``cot_langchain``, ``io_langchain``)
through LangGraph agent graphs.

**Key principle:** Existing prompt algorithms (io, sc, cot, tot, minimax,
heuristic, etc.) are delegated to ``super().choose_move()`` with zero
changes to the existing code.

Usage::

    from pokechamp.langchain_backend import LangChainBackend
    from pokechamp.langchain_player import LangChainPlayer

    player = LangChainPlayer(
        backend="gpt-4o",
        llm_backend=LangChainBackend("openai:gpt-4o"),
        prompt_algo="react",
    )
"""

from __future__ import annotations

import json
import re
import time
import traceback
import hashlib
from typing import Optional

from langchain_core.language_models import BaseChatModel
from poke_env.environment.abstract_battle import AbstractBattle
from poke_env.player.battle_order import BattleOrder
from poke_env.player.local_simulation import LocalSim

from pokechamp.agents.common import (
    action_to_battle_order,
    build_battle_state,
)
from pokechamp.agents.cot_agent import create_cot_agent
from pokechamp.agents.io_agent import create_io_agent
from pokechamp.agents.llm_logging import LLMLoggingCallback
from pokechamp.agents.react_agent import create_react_agent
from pokechamp.battle_memory import (
    BattleMemory,
    detect_plan_disruption,
    gather_preview_strategy,
    predict_opp_leads,
    refresh_own_team_roles,
    refresh_team_roles,
    update_opp_revealed,
    to_species_key,
)
from pokechamp.battle_tools import BattleContext, set_battle_context
from pokechamp.llm_player import LLMPlayer
from pokechamp.ollama_cloud_gate import (
    OllamaCloudSemaphoreTimeout,
    cloud_max_empty_retries,
    cloud_request_timeout_seconds,
    cloud_retry_delay_seconds,
    is_ollama_cloud_target,
    ollama_cloud_semaphore,
)
from pokechamp.ollama_player import OllamaPlayer


_PREVIEW_RETRY_FIELDS = (
    "first_response_empty",
    "retry_attempted",
    "retry_count",
    "retry_success",
    "attempt_count",
    "empty_response_count",
    "final_response_empty",
    "retry_exhausted",
    "retry_limit",
    "retry_backoff_seconds",
    "cloud_gate_enabled",
    "cloud_gate_acquired",
    "cloud_gate_timed_out",
    "cloud_gate_wait_seconds",
    "cloud_gate_hold_seconds",
    "cloud_gate_timeout_seconds",
    "cloud_request_timeout_seconds",
    "attempt_usage",
)


def _fold_usage(main_backend, aux_backend) -> None:
    """Fold an auxiliary backend's accumulated token usage onto ``main_backend``.

    EXP-060 feedback A1: preview/critic LLM calls run on SEPARATE backend
    instances whose per-backend counters the experiment script does not read
    (it reads ``player.llm.completion_tokens``). Move their
    ``completion_tokens`` / ``prompt_tokens`` onto the player's main backend
    and reset the auxiliary counters so each call is counted exactly once.
    """
    if not hasattr(main_backend, "completion_tokens") or not hasattr(
        aux_backend, "completion_tokens"
    ):
        return
    main_backend.completion_tokens += aux_backend.completion_tokens or 0
    main_backend.prompt_tokens += aux_backend.prompt_tokens or 0
    aux_backend.completion_tokens = 0
    aux_backend.prompt_tokens = 0


class LangChainPlayer(LLMPlayer):
    """Battle player that uses LangGraph agent workflows.

    Inherits all functionality from ``LLMPlayer``.  New prompt
    algorithms are handled by LangGraph graphs; existing algorithms
    fall through to the parent class unchanged.

    Supported new prompt_algo values:

    - ``"react"`` — ReAct agent with battle tool calling
    - ``"io_langchain"`` — Basic IO via LangGraph (baseline)
    - ``"cot_langchain"`` — Chain-of-thought via LangGraph

    Any other prompt_algo value is delegated to ``super().choose_move()``.
    """

    def __init__(self, *args, **kwargs):
        self._max_tokens = kwargs.pop("max_tokens", 8192)
        self._max_tool_calls = kwargs.pop("max_tool_calls", 5)
        # Bounded-memory (L4/L5) service; None = off (byte-identical to
        # the no-memory baseline). Popped before super().__init__ so the
        # legacy LLMPlayer constructor never sees it.
        self._memory_service = kwargs.pop("memory_service", None)
        # EXP-060 feedback A2: critic is now a separate LangChainBackend
        # INSTANCE. It WAS a model string, which ``get_LLM_action`` silently
        # ignored (EXP-059 self-criticism trap — the critic always ran on the
        # player's own model). None = disabled (default; EXP-059 screen 기각
        # 회수). A dedicated instance now actually reaches the intended model.
        self._critic_backend = kwargs.pop("critic_backend", None)
        # EXP-060 feedback A1: optional explicit spec for the preview backend.
        # When empty, the preview backend is built from the player backend's
        # own model_spec (same model, think=True) — the EXP-060 default.
        preview_backend_spec = kwargs.pop("preview_backend", None)
        # EXP-060 feedback B2: plan_reconcile node on by default; disable to
        # ablate the lever (C1 = refactor only, C2 = + reconcile).
        self._enable_plan_reconcile = kwargs.pop("enable_plan_reconcile", True)
        super().__init__(*args, **kwargs)
        self._agent_graphs = {}
        self._chat_model: Optional[BaseChatModel] = None
        self.json_parse_failures = 0
        self.action_fallbacks = 0
        self.in_turn_prompt_tokens = 0
        self.in_turn_completion_tokens = 0
        # Track decision counts per (battle_tag, turn) to assign
        # unique decision_index values when choose_move() is called
        # multiple times in the same turn.
        self._decision_counts: dict[str, int] = {}
        self._last_decision_turn: dict[str, int] = {}
        # Battle-scoped memory (design D, EXP-049a): one BattleMemory per
        # battle_tag, persisted across turns so the agent accumulates
        # opponent team roles, revealed moves/items/tera, and its own plan.
        self._battle_memory: dict[str, BattleMemory] = {}
        # Experiment observability only: explicit counters/statuses close
        # fail-open and preview-fallback false-zero gaps in result JSON.
        self.graph_invocation_errors = 0
        self.memory_retrieval_attempts = 0
        self.memory_retrieval_errors = 0
        self.memory_telemetry_errors = 0
        # Team preview precedes choose_move().  Track which battle already
        # reset the shared preview+turn memory accounting so turn 1 cannot
        # erase the lead retrieval/telemetry.
        self._memory_accounting_battle_tag: Optional[str] = None
        self._preview_status_by_battle: dict[str, str] = {}
        self._preview_retry_by_battle: dict[str, dict] = {}

        # EXP-060 feedback A1: dedicated PREVIEW backend (think=True), a
        # separate object from the in-turn ``self.llm`` (think=False).
        # Replaces the runtime mutation of a shared ``chat_model.think``
        # (toggled True then restored in finally) which leaked under
        # parallel / async / retry. Built from the same model_spec so
        # behavior matches EXP-060 except for the now-isolated thinking flag.
        # Falls back to ``self.llm`` when the backend is not a LangChainBackend
        # or construction fails — preview thinking is a quality boost, not a
        # correctness requirement.
        self.preview_llm = None
        try:
            from pokechamp.langchain_backend import LangChainBackend

            spec = preview_backend_spec
            if spec is None and isinstance(self.llm, LangChainBackend):
                spec = self.llm.model_spec
            if spec is not None:
                self.preview_llm = LangChainBackend(
                    spec,
                    temperature=getattr(self.llm, "temperature", 0.3),
                    max_tokens=self._max_tokens,
                    num_ctx=getattr(self.llm, "num_ctx", self._max_tokens),
                    think=True,
                )
        except Exception as e:
            print(
                f"[preview backend] could not build separate think=True "
                f"backend ({e}); falling back to self.llm (no thinking)."
            )
            self.preview_llm = None

    def _get_chat_model(self) -> BaseChatModel:
        """Get or create the LangChain chat model from the backend."""
        if self._chat_model is not None:
            return self._chat_model

        # If the backend is already a LangChainBackend, extract the model
        from pokechamp.langchain_backend import LangChainBackend

        if isinstance(self.llm, LangChainBackend):
            self._chat_model = self.llm.chat_model
        else:
            # Lazy import to avoid hard dependency
            from langchain.chat_models import init_chat_model

            # Map common backend strings to LangChain provider specs
            backend = self.backend
            if "gpt" in backend and not backend.startswith("openai/"):
                model_spec = f"openai:{backend}"
            elif "gemini" in backend:
                model_spec = f"google_genai:{backend}"
            elif backend.startswith("ollama/"):
                model_spec = f"ollama:{backend.replace('ollama/', '')}"
            else:
                model_spec = f"openai:{backend}"

            self._chat_model = init_chat_model(
                model_spec,
                temperature=self.temperature,
                max_tokens=self._max_tokens,
            )

        return self._chat_model

    def _get_graph(self, algo: str):
        """Get or create a compiled agent graph for the given algorithm."""
        if algo in self._agent_graphs:
            return self._agent_graphs[algo]

        llm = self._get_chat_model()

        if algo == "react":
            graph = create_react_agent(
                llm,
                max_tool_calls=self._max_tool_calls,
                enable_plan_reconcile=self._enable_plan_reconcile,
            )
        elif algo == "io_langchain":
            graph = create_io_agent(llm)
        elif algo == "cot_langchain":
            graph = create_cot_agent(llm)
        else:
            raise ValueError(f"Unknown LangGraph algorithm: {algo}")

        self._agent_graphs[algo] = graph
        return graph

    # ------------------------------------------------------------------
    # Team preview: strategic lead + win-plan seed (EXP-050a, human-thought point 1)
    # ------------------------------------------------------------------

    # Reuses the parent ``_LEAD_SELECTION_SYSTEM_PROMPT``'s 6 lead-selection
    # considerations verbatim (no new instructional prose — EXP-002~004 / 049a
    # bloat guard), then extends the OUTPUT to also produce a battle-long win
    # plan. my_plan definition mirrors STRATEGY_SYSTEM_PROMPT (react_agent) so
    # the first turn's strategy node follows an already-formed long-term plan
    # instead of restating this turn's action (the 049a failure mode).
    _PREVIEW_SYSTEM_PROMPT = (
        "You are an expert competitive Pokemon gen9ou (OverUsed singles 6v6) "
        "team analyst. Your task is to choose the optimal lead Pokemon and "
        "team order, AND to formulate the win plan for the WHOLE battle.\n\n"
        "Key considerations for lead selection in gen9ou singles:\n"
        "1. Type matchup advantage against the opponent's likely leads\n"
        "2. Speed tier - outspeeding the opponent's likely lead is critical\n"
        "3. Entry hazard setting (Stealth Rock, Spikes) vs anti-lead "
        "(Defog, Rapid Spin, Taunt)\n"
        "4. Lead momentum - can your lead force a favorable switch or get "
        "an early KO?\n"
        "5. Team order after the lead - order remaining Pokemon by how soon "
        "you might need them as switch-ins\n"
        "6. Synergy - your lead should set up the rest of your team for success\n\n"
        "Opponent data is limited during team preview: you can see their "
        "species, types, base stats, and possible abilities, but NOT their "
        "exact moves, items, or abilities.\n\n"
        "my_plan must describe how you win the WHOLE battle, NOT the first "
        'turn. GOOD: "Set Stealth Rock with Ting-Lu early, then sweep with '
        "Gholdengo once the opponent's special wall is removed.\" "
        'BAD (this is one turn, not a plan): "Lead with Ting-Lu and use '
        'Stealth Rock."\n\n'
        "Respond with ONLY a JSON object, no prose, no code fences:\n"
        '{"team_order": "<6-digit order, FIRST digit is your lead>", '
        '"my_plan": "<your long-term win path>", '
        '"opp_win_condition": "<their long-term win path>"}'
    )

    # EXP-059: second-pass critic. Generic consistency review — no hardcoded
    # game rules, so it generalises across weather / Trick Room / screens /
    # hazard / setup strategies alike (plan §6, user decision against rule
    # injection). Catches lead-selection-feedback class bugs (team_order vs
    # my_plan contradiction: e.g. an enabler placed after the mon that needs
    # its condition, so the plan's premise is broken at battle start).
    _PREVIEW_CRITIC_PROMPT = (
        "You are a critical reviewer for a Pokemon gen9ou team-preview "
        "decision. Another analyst produced a team_order (6-digit "
        "permutation, FIRST digit = lead), a my_plan (how WE win the whole "
        "battle), and an opp_win_condition (how the OPPONENT wins). Your "
        "job: check whether these three are MUTUALLY CONSISTENT and "
        "consistent with the team's actual capabilities — and FIX the "
        "team_order if a contradiction breaks the plan at the start.\n\n"
        "Do NOT re-plan from scratch and do NOT rewrite my_plan. Only flag "
        "REAL contradictions — for example when the plan's premise, whatever "
        "it is (a field condition like weather/terrain/Trick Room, a speed "
        "tier, an entry-hazard rhythm, a setup-then-sweep sequence, screens), "
        "requires a specific teammate or condition to be in place, but the "
        "team_order puts that enabler AFTER (not before) the Pokemon that "
        "needs it, so the premise is broken when the battle starts. Also "
        "flag: the chosen lead cannot do what my_plan says the lead does; or "
        "my_plan and opp_win_condition describe the same threat "
        "contradictorily.\n\n"
        "If the decision is already consistent, return consistent=true and "
        "revised_team_order=null. If not, return a REVISED team_order (still "
        "a permutation of 1..6, lead first) that makes the plan executable, "
        "and name the single most important contradiction you fixed.\n\n"
        "Respond with ONLY a JSON object, no prose, no code fences:\n"
        '{"consistent": true|false, '
        '"revised_team_order": "<6-digit permutation, lead first> or null", '
        '"issues": ["<short contradiction>", ...], '
        '"rationale": "<one sentence on the key fix>"}'
    )

    def set_own_pack(self, sets):
        """Store the parsed own-team pack for info recovery (EXP-050d).

        ``sets`` is the List[TeambuilderPokemon] from FixedTeamProvider — the
        ability/item/EV/nature/IV source that poke_env does not surface at
        teampreview (own ability/item Unknown) nor to the oracle (EV=0).
        """
        self._own_pack_latest = sets

    def _overlay_own_pack(self, battle):
        """Attach the parsed own-team set to each own Pokemon as ``_own_pack_set``.

        Downstream consumers (teampreview ability/item, oracle EV/nature/IV,
        lead matrix ability) read own-team info poke_env does not expose.
        Idempotent; no-op when no pack (random/teamloader mode).
        """
        own_pack = getattr(self, "_own_pack_latest", None)
        if not own_pack:
            return
        pack_map = {
            to_species_key(getattr(m, "species", "") or ""): m for m in own_pack
        }
        team = getattr(battle, "team", None) or {}
        for mon in team.values():
            key = to_species_key(getattr(mon, "species", "") or "")
            if key in pack_map:
                mon._own_pack_set = pack_map[key]

    @staticmethod
    def _new_preview_retry_info() -> dict:
        """Return the stable telemetry shape for one preview request."""
        return {
            "first_response_empty": False,
            "retry_attempted": False,
            "retry_count": 0,
            "retry_success": None,
            "attempt_count": 0,
            "empty_response_count": 0,
            "final_response_empty": None,
            "retry_exhausted": False,
            "retry_limit": 0,
            "retry_backoff_seconds": 0.0,
            "cloud_gate_enabled": False,
            "cloud_gate_acquired": False,
            "cloud_gate_timed_out": False,
            "cloud_gate_wait_seconds": 0.0,
            "cloud_gate_hold_seconds": 0.0,
            "cloud_gate_timeout_seconds": None,
            "cloud_request_timeout_seconds": None,
            "attempt_usage": [],
        }

    @staticmethod
    def _preview_response(result):
        """Extract response content from the backend compatibility tuple."""
        return result[0] if isinstance(result, tuple) else result

    @staticmethod
    def _is_empty_preview_response(response) -> bool:
        """Treat only absent or whitespace-only final content as empty."""
        return response is None or (isinstance(response, str) and not response.strip())

    @staticmethod
    def _is_ollama_cloud_preview_backend(preview_backend) -> bool:
        """Detect direct Cloud routing and local-daemon Cloud model tags."""
        spec = str(getattr(preview_backend, "model_spec", "") or "")
        if spec:
            return spec.startswith("ollama:") and is_ollama_cloud_target(spec)
        model = str(getattr(preview_backend, "model", "") or "")
        return (
            isinstance(preview_backend, OllamaPlayer)
            and bool(model)
            and (is_ollama_cloud_target(model))
        )

    def _invoke_preview_with_empty_retry(
        self,
        preview_backend,
        user_prompt: str,
        retry_info: dict,
    ):
        """Hold the Cloud slot while retrying empty teampreview responses.

        EXP-075 targets a transport-level empty final response. Non-empty
        malformed output and exceptions retain the existing fallback policy;
        retries do not leak into ReAct/tool calls, where empty content can be
        a valid tool-call response. The default is three additional attempts
        with 1/2/4-second backoff, all under one outer cross-process lease.
        """
        call_kwargs = {
            "system_prompt": self._PREVIEW_SYSTEM_PROMPT,
            "user_prompt": user_prompt,
            "temperature": 0.3,
            "max_tokens": min(self._max_tokens, 8192),
        }
        spec = str(getattr(preview_backend, "model_spec", "") or "")
        model = str(getattr(preview_backend, "model", "") or "")
        cloud_enabled = self._is_ollama_cloud_preview_backend(preview_backend)
        retry_limit = cloud_max_empty_retries() if cloud_enabled else 0
        retry_info["retry_limit"] = retry_limit
        retry_info["cloud_request_timeout_seconds"] = (
            cloud_request_timeout_seconds() if cloud_enabled else None
        )
        gate_target = (spec or model) if cloud_enabled else ""
        gate = ollama_cloud_semaphore(
            gate_target,
            label="preview-retry-sequence",
        )
        lease = gate.lease
        try:
            try:
                with gate as lease:
                    retry_info["cloud_gate_enabled"] = lease.enabled
                    retry_info["cloud_gate_acquired"] = lease.acquired
                    retry_info["cloud_gate_wait_seconds"] = round(
                        lease.wait_seconds,
                        6,
                    )
                    retry_info["cloud_gate_timeout_seconds"] = lease.timeout_seconds

                    response = None
                    for attempt_index in range(retry_limit + 1):
                        if attempt_index > 0:
                            retry_info["retry_attempted"] = True
                            retry_info["retry_count"] = attempt_index
                            retry_info["retry_success"] = False
                            delay = cloud_retry_delay_seconds(attempt_index)
                            retry_info["retry_backoff_seconds"] += delay
                            print(
                                "[teampreview EXP-075] empty response; "
                                f"holding Cloud slot for retry "
                                f"{attempt_index}/{retry_limit}"
                            )
                            if delay > 0:
                                time.sleep(delay)

                        retry_info["attempt_count"] += 1
                        prompt_before = getattr(preview_backend, "prompt_tokens", None)
                        completion_before = getattr(
                            preview_backend, "completion_tokens", None
                        )
                        try:
                            result = preview_backend.get_LLM_action(**call_kwargs)
                        except Exception as exc:
                            prompt_after = getattr(
                                preview_backend, "prompt_tokens", None
                            )
                            completion_after = getattr(
                                preview_backend, "completion_tokens", None
                            )
                            retry_info["attempt_usage"].append(
                                {
                                    "attempt": attempt_index + 1,
                                    "prompt_tokens": self._counter_delta(
                                        prompt_before, prompt_after
                                    ),
                                    "completion_tokens": self._counter_delta(
                                        completion_before, completion_after
                                    ),
                                    "response_empty": None,
                                    "error_type": type(exc).__name__,
                                }
                            )
                            raise
                        response = self._preview_response(result)
                        is_empty = self._is_empty_preview_response(response)
                        provider_metadata = dict(
                            getattr(preview_backend, "last_response_metadata", {}) or {}
                        )
                        retry_info["attempt_usage"].append(
                            {
                                "attempt": attempt_index + 1,
                                "prompt_tokens": self._counter_delta(
                                    prompt_before,
                                    getattr(preview_backend, "prompt_tokens", None),
                                ),
                                "completion_tokens": self._counter_delta(
                                    completion_before,
                                    getattr(
                                        preview_backend,
                                        "completion_tokens",
                                        None,
                                    ),
                                ),
                                "response_empty": is_empty,
                                "error_type": None,
                                "provider_model": provider_metadata.get(
                                    "provider_model"
                                ),
                                "endpoint_mode": provider_metadata.get("endpoint_mode"),
                            }
                        )
                        retry_info["final_response_empty"] = is_empty
                        if attempt_index == 0:
                            retry_info["first_response_empty"] = is_empty
                        if not is_empty:
                            if attempt_index > 0:
                                retry_info["retry_success"] = True
                            return response

                        retry_info["empty_response_count"] += 1
                        if attempt_index == retry_limit:
                            retry_info["retry_exhausted"] = cloud_enabled
                            return response
            except OllamaCloudSemaphoreTimeout:
                retry_info["cloud_gate_timed_out"] = True
                retry_info["cloud_gate_enabled"] = lease.enabled
                retry_info["cloud_gate_acquired"] = lease.acquired
                retry_info["cloud_gate_wait_seconds"] = round(
                    lease.wait_seconds,
                    6,
                )
                retry_info["cloud_gate_timeout_seconds"] = lease.timeout_seconds
                raise
        finally:
            if lease is not None:
                retry_info["cloud_gate_hold_seconds"] = round(
                    lease.hold_seconds,
                    6,
                )
            # All attempts accumulate on the dedicated preview backend.
            # Fold once after the bounded request so no attempt is omitted or
            # counted twice in experiment token totals.
            if preview_backend is not self.llm:
                _fold_usage(self.llm, preview_backend)

    @staticmethod
    def _counter_delta(before, after):
        """Return an auditable non-negative token-counter delta, or ``None``."""

        if (
            not isinstance(before, (int, float))
            or isinstance(before, bool)
            or not isinstance(after, (int, float))
            or isinstance(after, bool)
            or after < before
        ):
            return None
        return int(after - before)

    def _begin_memory_battle(self, battle_tag: str) -> None:
        """Reset memory accounting once across preview and in-battle play."""

        service = getattr(self, "_memory_service", None)
        if service is None:
            return
        tag = str(battle_tag or "")
        if getattr(self, "_memory_accounting_battle_tag", None) == tag:
            return
        self._memory_accounting_battle_tag = tag
        self.memory_retrieval_attempts = 0
        self.memory_retrieval_errors = 0
        self.memory_telemetry_errors = 0
        try:
            service.per_battle_telemetry_reset()
        except Exception:
            self.memory_telemetry_errors += 1

    def teampreview(self, battle: AbstractBattle) -> str:
        """Team preview: LLM oneshot -> /team order + BattleMemory win-plan seed.

        EXP-050a (human-thought point 1). Seeds ``my_plan`` /
        ``opp_win_condition`` so the first turn's strategy node follows an
        already-formed plan instead of formulating one from scratch (the
        EXP-049a short-term-restatement failure mode). Falls back to
        ``random_teampreview`` on any error or when disabled.
        """
        if not self.enable_llm_lead_selection:
            self._log_preview(battle, status="lead_selection_disabled")
            return self.random_teampreview(battle)

        retry_info = self._new_preview_retry_info()
        user_prompt = None
        try:
            own_team = list(battle.team.values())
            opp_team = list(battle._teampreview_opponent_team)
            if not own_team:
                self._log_preview(battle, status="no_own_team_fallback")
                return self.random_teampreview(battle)

            # teampreview() runs before the first choose_move(), so create +
            # seed the memory here. choose_move() keeps an existing memory
            # for this battle_tag (see the guard there), so the seed survives.
            memory = self._battle_memory.get(battle.battle_tag)
            if memory is None:
                memory = BattleMemory()
                self._battle_memory[battle.battle_tag] = memory
            refresh_own_team_roles(memory, battle)
            refresh_team_roles(memory, battle)
            self._overlay_own_pack(battle)  # EXP-050d: own ability/EV recovery

            # Lead selection is a first-class turn-0 memory decision.  Build
            # the public-only snapshot before prompt assembly so read_only can
            # prepend retrieved lessons; shadow retrieves and records the same
            # telemetry while leaving the prompt byte-identical.
            preview_snapshot = None
            preview_context = None
            memory_service = getattr(self, "_memory_service", None)
            if memory_service is not None:
                self._begin_memory_battle(battle.battle_tag)
                self.memory_retrieval_attempts += 1
                try:
                    from pokechamp.memory import build_preview_memory_snapshot

                    preview_snapshot = build_preview_memory_snapshot(
                        battle,
                        battle_format=self.format,
                        provenance=memory_service.provenance,
                        experience_index=getattr(memory_service, "experience_index", 0),
                    )
                    preview_context = memory_service.retrieve(preview_snapshot)
                except Exception as e:
                    self.memory_retrieval_errors += 1
                    print(
                        f"Preview memory retrieval error: {e}. "
                        "Continuing without memory."
                    )
                    preview_snapshot = None
                    preview_context = None

            # EXP-050a v2: full-info analysis (bloat limit lifted per user
            # policy) — opponent likely-lead prediction, Smogon strategy
            # overviews for all 12 mons, per-pokemon role labels. Surfaced as
            # structured context so the LLM grounds a rich long-term win plan.
            opp_leads = predict_opp_leads(battle, memory, top_n=6)
            own_species = [getattr(m, "species", "") or "" for m in own_team]
            opp_species = [getattr(m, "species", "") or "" for m in opp_team]
            strategy = gather_preview_strategy(
                [s for s in own_species + opp_species if s], cap=0
            )

            team_data = self._format_lead_selection_data(own_team, opp_team)
            user_prompt = self._create_lead_selection_prompt(team_data)
            # Replace the parent prompt's trailing "Respond with ONLY a
            # 6-digit number" instruction (it conflicts with JSON output)
            # and append the role-balance brief + JSON instruction.
            marker = "Respond with ONLY a 6-digit number"
            idx = user_prompt.find(marker)
            if idx > 0:
                user_prompt = user_prompt[:idx].rstrip()
            user_prompt += "\n\n" + self._render_role_balance_brief(memory)
            user_prompt += "\n\n" + self._render_preview_analysis(
                memory, opp_leads, strategy
            )
            # EXP-050e: lead payoff matrix REMOVED. In 050c/050d it conflicted
            # with ability recovery — the role-based matrix flagged weather
            # sweepers (Kingdra Swift Swim, Excadrill Sand Rush) as `preserve`
            # (avoid leading), but in weather teams those ARE the win-con lead.
            # ability/item info (050d recovery) + Smogon overview now drive lead
            # selection without the matrix (050d: 50%, −20pp with matrix).
            user_prompt += (
                "\n\nRespond with ONLY a JSON object (no prose, no code "
                'fences): {"team_order":"<6-digit, first is lead>",'
                '"my_plan":"<long-term win path>",'
                '"opp_win_condition":"<their long-term win path>"}'
            )
            if preview_context is not None and preview_context.rendered_context:
                user_prompt = preview_context.rendered_context + user_prompt

            # EXP-060 feedback A1: thinking mode now lives on a SEPARATE
            # backend instance (``self.preview_llm``, think=True) instead of
            # mutating the shared ``chat_model.think`` and restoring it in
            # finally. glm-5.1:cloud reasons over game rules (e.g. weather
            # setter precedes its abuser) in the thinking phase → a better
            # lead / team_order / my_plan without injecting rules into the
            # prompt. Falls back to ``self.llm`` (no thinking) if the preview
            # backend is unavailable. Token usage is folded onto the player's
            # main backend counters so the experiment script (which reads
            # ``player.llm.completion_tokens``) still captures preview cost.
            preview_backend = self.preview_llm or self.llm
            response = self._invoke_preview_with_empty_retry(
                preview_backend,
                user_prompt,
                retry_info,
            )

            order, seed = self._parse_preview_response(response, len(own_team))

            # EXP-059: second-pass critic reviews team_order vs my_plan for
            # internal consistency (generic — no hardcoded rules). If it finds
            # a contradiction and returns a valid revised order, adopt it.
            # Catches lead-selection-feedback class bugs (e.g. a field enabler
            # placed after the mon whose plan premise needs it).
            critic_info = None
            if order:
                critic_info = self._run_preview_critic(
                    battle, own_team, opp_team, order, seed
                )
                if critic_info and critic_info.get("revised_order"):
                    order = critic_info["revised_order"]
                    critic_info["applied"] = True
                elif critic_info:
                    critic_info["applied"] = False

            memory_decision = None
            if (
                order
                and memory_service is not None
                and preview_snapshot is not None
                and preview_context is not None
            ):
                lead_species = str(
                    getattr(own_team[int(order[0]) - 1], "species", "") or ""
                )
                from pokechamp.memory import action_to_id

                lead_action_id = action_to_id({"lead": lead_species})
                prompt_hash = hashlib.sha256(
                    (self._PREVIEW_SYSTEM_PROMPT + "\n\0\n" + user_prompt).encode(
                        "utf-8"
                    )
                ).hexdigest()
                try:
                    recorded = memory_service.record_decision(
                        preview_snapshot,
                        preview_context,
                        action_chosen=json.dumps(
                            {"lead": lead_species}, sort_keys=True
                        ),
                        legal_action_count=len(preview_snapshot.available_actions),
                        executed_action_id=lead_action_id,
                        action_legal=(
                            lead_action_id in preview_snapshot.available_actions
                        ),
                        fallback_used=False,
                        prompt_hash=prompt_hash,
                        raw_action={"lead": lead_species},
                        parse_valid=True,
                    )
                    if recorded is False:
                        self.memory_telemetry_errors += 1
                    memory_service.per_battle_telemetry_accumulate(preview_context)
                except Exception:
                    self.memory_telemetry_errors += 1
                memory_decision = {
                    "snapshot_id": preview_snapshot.snapshot_id,
                    "snapshot_fingerprint": preview_snapshot.fingerprint(),
                    "decision_type": "lead",
                    "prompt_hash": prompt_hash,
                    "proposed_action_id": lead_action_id,
                    "actual_action_id": lead_action_id,
                    "legal_action_ids": list(preview_snapshot.available_actions),
                    "memory_telemetry": preview_context.telemetry(),
                }

            self._log_preview(
                battle,
                status="llm_ok" if order else "parse_fail_fallback",
                order=order,
                seed=seed,
                response=response,
                system_prompt=self._PREVIEW_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                extra={
                    **self._preview_trace_extra(critic_info),
                    **retry_info,
                    **(
                        {"memory_decision": memory_decision}
                        if memory_decision is not None
                        else {}
                    ),
                },
            )
            if order:
                if seed.get("my_plan"):
                    memory.my_plan = seed["my_plan"]
                    # EXP-060 feedback B1: seed = plan_version 0; record the
                    # preview plan as the first history entry (idempotent —
                    # teampreview runs once per battle).
                    memory.plan_version = 0
                    if not memory.plan_history:
                        memory.plan_history.append(
                            {
                                "turn": 0,
                                "source": "teampreview",
                                "plan": seed["my_plan"],
                                "reason": "preview seed",
                                "status": "seed",
                            }
                        )
                if seed.get("opp_win_condition"):
                    memory.opp_win_condition = seed["opp_win_condition"]
                memory.preview_seed_turn = 0
                crit_tag = ""
                if critic_info:
                    crit_tag = (
                        " critic=REVISED"
                        if critic_info.get("applied")
                        else " critic=ok"
                    )
                print(
                    f"[teampreview 050a] order={order} "
                    f"plan_seed={bool(seed.get('my_plan'))}{crit_tag}"
                )
                return f"/team {order}"
        except Exception as e:
            import traceback

            tb = traceback.format_exc()
            print(f"[teampreview 050a] Error: {e}\n{tb}")
            self._log_preview(
                battle,
                status="exception_fallback",
                system_prompt=self._PREVIEW_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                error=tb,
                extra={
                    **self._preview_trace_extra(None),
                    **retry_info,
                },
            )

        return self.random_teampreview(battle)

    # ------------------------------------------------------------------
    # EXP-059: teampreview consistency critic (second-pass LLM, generic)
    # ------------------------------------------------------------------

    def _preview_trace_extra(self, critic_info) -> dict:
        """EXP-060 feedback A3: record which backend / model / think-flag
        actually ran for the preview oneshot and the critic, so a silent
        no-op flag (the EXP-059 ``model=`` trap) is visible from the log
        alone — without re-reading code."""
        prev = self.preview_llm if self.preview_llm is not None else self.llm

        def _model_of(b):
            cm = getattr(b, "chat_model", None)
            return getattr(cm, "model", None)

        return {
            "preview_backend": getattr(prev, "model_spec", None),
            "preview_model": _model_of(prev),
            "preview_think": bool(getattr(prev, "think", False)),
            "preview_provider_metadata": dict(
                getattr(prev, "last_response_metadata", {}) or {}
            ),
            "turn_backend": getattr(self.llm, "model_spec", None),
            "turn_model": _model_of(self.llm),
            "turn_think": bool(getattr(self.llm, "think", False)),
            "critic_enabled": self._critic_backend is not None,
            "critic_backend": getattr(self._critic_backend, "model_spec", None),
            "critic_provider_metadata": dict(
                getattr(self._critic_backend, "last_response_metadata", {}) or {}
            ),
            "critic": critic_info,
        }

    def _render_critic_brief(self, own_team, opp_team, order, seed) -> str:
        """Compact team brief for the critic (EXP-059).

        Own team: slot | species | ability (the ability is what surfaces field
        enablers/abusers — Drizzle/Swift Swim/etc — without hardcoding which
        abilities those are). Opp team: slot | species. Then the analyst's
        decision (order, my_plan, opp_win_condition) to review.
        """
        lines = ["YOUR TEAM (slot: species | ability):"]
        for i, mon in enumerate(own_team, start=1):
            pack = getattr(mon, "_own_pack_set", None)
            ability = (
                (getattr(pack, "ability", None) if pack else None)
                or getattr(mon, "ability", None)
                or "Unknown"
            )
            species = getattr(mon, "species", "") or "?"
            lines.append(f"  {i}: {species} | {ability}")
        lines.append("OPPONENT TEAM (slot: species):")
        for i, mon in enumerate(opp_team, start=1):
            species = getattr(mon, "species", "") or "?"
            lines.append(f"  {i}: {species}")
        lines.append("ANALYST'S DECISION:")
        lines.append(f"  team_order: {order}  (FIRST digit = lead)")
        lines.append(f"  my_plan: {seed.get('my_plan', '')}")
        lines.append(f"  opp_win_condition: {seed.get('opp_win_condition', '')}")
        lines.append(
            "Review for internal consistency. If the plan's premise needs a "
            "teammate/condition the order does NOT put in place at the start, "
            "revise the order (permutation of 1..6, lead first)."
        )
        return "\n".join(lines)

    @staticmethod
    def _parse_critic_response(text: str, team_size: int) -> dict:
        """Parse the critic JSON into {consistent, revised_order, issues,
        rationale}. revised_order is None when absent or not a valid
        permutation, so a bad critic suggestion is silently ignored."""
        out = {
            "consistent": True,
            "revised_order": None,
            "issues": [],
            "rationale": "",
        }
        if not text:
            return out
        raw = text.strip()
        if raw.startswith("```"):
            raw = raw.strip("`")
            if raw[:4].lower() == "json":
                raw = raw[4:]
        try:
            obj = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            # Fallback: scan for a permutation anywhere in the text.
            m = re.search(r"\b(\d{%d})\b" % team_size, raw)
            if m and LangChainPlayer._is_valid_team_order(m.group(1), team_size):
                out["consistent"] = False
                out["revised_order"] = m.group(1)
            return out
        if not isinstance(obj, dict):
            return out
        out["consistent"] = bool(obj.get("consistent", True))
        issues = obj.get("issues") or []
        out["issues"] = [str(x) for x in issues][:6]
        out["rationale"] = str(obj.get("rationale") or "")
        rev = obj.get("revised_team_order")
        if isinstance(rev, str):
            digits = "".join(ch for ch in rev if ch.isdigit())
            if LangChainPlayer._is_valid_team_order(digits, team_size):
                out["revised_order"] = digits
        return out

    def _run_preview_critic(
        self, battle, own_team, opp_team, order, seed
    ) -> Optional[dict]:
        """Call the critic LLM and return its verdict (EXP-059).

        Returns None on any failure (no order change). Uses the dedicated
        ``self._critic_backend`` LangChainBackend instance (EXP-060 feedback
        A2 — previously a model string silently ignored by
        ``get_LLM_action``, so the critic always ran on the player's own
        model). The critic only REVIEWS; a revised order is adopted only if
        it is a valid permutation.
        """
        # EXP-059 screen 기각(6/10) 회수: critic는 ``--critic_backend`` 명시
        # 시만 동작. 기본(None) = 비활성 → 깨끗한 베이스. (과교정 의심: N=10
        # 에서 9/10 revised. 신중화는 별도 EXP.)
        if not self._critic_backend:
            return None
        try:
            brief = self._render_critic_brief(own_team, opp_team, order, seed)
            # EXP-060 feedback A2: call the critic's OWN backend directly so
            # it actually uses the intended model (was no-op'd via model=).
            _resp = self._critic_backend.get_LLM_action(
                system_prompt=self._PREVIEW_CRITIC_PROMPT,
                user_prompt=brief,
                temperature=0.2,
                max_tokens=1024,
            )
            resp = _resp[0] if isinstance(_resp, tuple) else _resp
            _fold_usage(self.llm, self._critic_backend)
            verdict = self._parse_critic_response(resp, len(own_team))
            verdict["critic_response"] = resp or ""
            verdict["critic_backend"] = getattr(
                self._critic_backend, "model_spec", None
            )
            return verdict
        except Exception as e:
            print(f"[teampreview critic] Error: {e}")
            return None

    def _render_lead_matrix(self, matrix: list) -> str:
        """Render the lead payoff matrix (EXP-050c) as compact prompt text.

        Ranked by expected value (avg over opponent top leads) with worst-case
        and a lead mode. Tells the LLM to choose lead mode first, then the
        Pokemon, and to prefer robust (high worst-case) leads that preserve
        late-game win conditions (codex lead-selection feedback).
        """
        if not matrix:
            return ""
        lines = [
            "LEAD PAYOFF MATRIX (own lead candidates ranked by expected value",
            "over opponent top-3 predicted leads; cells = offense / forced-out",
            "risk / speed adv / score):",
            "  rank | lead          | mode       | avg    | worst  | roles",
        ]
        for i, r in enumerate(matrix, 1):
            roles = ", ".join(r["roles"]) or "-"
            lines.append(
                f"  {i:>2}   | {r['species']:<12} | {r['mode']:<10} "
                f"| {r['avg']:+5.2f} | {r['worst']:+5.2f} | {roles}"
            )
        lines.append("  cell detail (top candidates):")
        for r in matrix[:4]:
            cells = "; ".join(
                f"vs {c['opp']} off {c['off']:.1f}/risk {c['def']:.1f}"
                f"/spe {c['spe_adv']:+d}/{c['score']:+.2f}"
                for c in r["cells"]
            )
            lines.append(f"    {r['species']}: {cells}")
        lines.append(
            "  Lead guidance: pick the lead MODE first, then the Pokemon -"
            " proactive (hazard/pivot to open the game-plan), pressure (KO"
            " threat), anti_lead (survive their lead), or preserve (keep a"
            " late-game win con OFF the lead). Prefer high avg AND high"
            " worst-case (robust across opp leads)."
        )
        return "\n".join(lines)

    def _log_preview(
        self,
        battle: AbstractBattle,
        status: str,
        order: Optional[str] = None,
        seed: Optional[dict] = None,
        response: Optional[str] = None,
        system_prompt: Optional[str] = None,
        user_prompt: Optional[str] = None,
        error: Optional[str] = None,
        extra: Optional[dict] = None,
    ) -> None:
        """Append a team-preview decision record to ``preview_llm_log.jsonl``.

        teampreview() runs OUTSIDE the LangGraph (it is a player method), so
        its oneshot LLM call is not captured by ``LLMLoggingCallback`` /
        ``langgraph_llm_log.jsonl``. This writes a separate per-battle record so
        the lead-selection + win-plan reasoning is inspectable (EXP-050a).
        No-op when ``log_dir`` is unset or writing fails — logging must never
        break a battle. ``status`` is one of: ``llm_ok`` (order parsed),
        ``parse_fail_fallback`` (LLM ran but order unparseable → random),
        ``exception_fallback`` (error → random).
        """
        battle_tag = str(getattr(battle, "battle_tag", "") or "")
        if battle_tag:
            statuses = getattr(self, "_preview_status_by_battle", None)
            if not isinstance(statuses, dict):
                statuses = {}
                self._preview_status_by_battle = statuses
            statuses[battle_tag] = status
            if extra and any(key in extra for key in _PREVIEW_RETRY_FIELDS):
                retries = getattr(self, "_preview_retry_by_battle", None)
                if not isinstance(retries, dict):
                    retries = {}
                    self._preview_retry_by_battle = retries
                retries[battle_tag] = {
                    key: extra.get(key) for key in _PREVIEW_RETRY_FIELDS
                }
        log_dir = getattr(self, "log_dir", None)
        if not log_dir:
            return
        import os
        from datetime import datetime

        # EXP-060 feedback A3 fix: teampreview() runs at battle start, before
        # the experiment script creates log_dir — ensure the dir exists so the
        # preview record is never silently dropped (the smoke no-log bug).
        os.makedirs(log_dir, exist_ok=True)

        entry = {
            "timestamp": datetime.now().isoformat(),
            "battle_tag": battle_tag or None,
            "status": status,
            "order": order,
        }
        if seed is not None:
            entry["seed"] = seed
        if response is not None:
            entry["response"] = response or ""
        if system_prompt is not None:
            entry["system_prompt"] = system_prompt or ""
        if user_prompt is not None:
            entry["user_prompt"] = user_prompt or ""
        if error:
            entry["error"] = error or ""
        if extra:
            entry.update(extra)
        try:
            path = os.path.join(log_dir, "preview_llm_log.jsonl")
            existed = os.path.exists(path)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            if not existed:
                directory = os.open(
                    log_dir,
                    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
                )
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except Exception:
            pass

    @staticmethod
    def _render_role_balance_brief(memory: BattleMemory) -> str:
        """One-line role balance for both teams (EXP-050a).

        Aggregates only (category counts) — per-role listing would bloat the
        prompt (EXP-049a lesson). Used at team preview to ground the win-plan.
        """

        def _fmt(bal: dict) -> str:
            if not bal:
                return "unknown"
            items = sorted(bal.items(), key=lambda kv: (-kv[1], kv[0]))
            return ", ".join(f"{cat} x{n}" for cat, n in items)

        return (
            f"Your team roles: {_fmt(memory.my_role_balance)}\n"
            f"Opponent team roles: {_fmt(memory.opp_role_balance)}"
        )

    @staticmethod
    def _render_preview_analysis(
        memory: BattleMemory,
        opp_leads: list,
        strategy: dict,
    ) -> str:
        """Structured preview analysis for the full-info win-plan prompt (EXP-050a v2).

        Bloat limit lifted per user policy: surfaces likely opponent leads,
        per-pokemon role labels (own + opp), and Smogon strategy overviews for
        all species so the LLM grounds a rich long-term win plan.
        """
        lines = ["## Preview Analysis (structured — ground your win plan here)"]

        if opp_leads:
            lines.append("\nLikely opponent leads (speed tier + role + type threat):")
            for d in opp_leads:
                roles = ", ".join(d.get("roles") or []) or "n/a"
                lines.append(
                    f"  - {d['species']} (Spe {d['speed']}, roles: {roles}, "
                    f"type-threat {d['type_threat']})"
                )

        def _role_line(key: str, rlist: list) -> str:
            labels = ", ".join(
                f"{r.get('category', '')}/{r.get('role', '')}" for r in rlist
            )
            return f"  - {key}: {labels or 'n/a'}"

        if memory.my_team_roles:
            lines.append("\nYour team roles (per species):")
            for key, rlist in memory.my_team_roles.items():
                lines.append(_role_line(key, rlist))

        if memory.opp_team_roles:
            lines.append("\nOpponent team roles (per species):")
            for key, rlist in memory.opp_team_roles.items():
                lines.append(_role_line(key, rlist))

        if strategy:
            lines.append(
                "\nSmogon strategy overviews (checks / weaknesses / win paths):"
            )
            for key, ov in strategy.items():
                lines.append(f"  [{key}]\n  {ov}")

        return "\n".join(lines)

    @staticmethod
    def _parse_preview_response(text: str, team_size: int) -> tuple:
        """Parse the preview LLM JSON into ``(team_order, seed)``.

        ``team_order`` is validated as a permutation of 1..team_size (reuses
        the parent's digit-extraction fallback for robustness). ``seed``
        holds ``my_plan`` / ``opp_win_condition`` (may be empty). Returns
        ``(None, {})`` on parse failure so the caller falls back to
        ``random_teampreview``.
        """
        if not text:
            return None, {}
        raw = text.strip()
        # Strip markdown code fences if present.
        if raw.startswith("```"):
            raw = raw.strip("`")
            if raw[:4].lower() == "json":
                raw = raw[4:]

        plan = ""
        win = ""
        order = None
        try:
            obj = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            obj = None

        if isinstance(obj, dict):
            order_val = obj.get("team_order") or obj.get("order")
            if isinstance(order_val, str):
                digits = "".join(ch for ch in order_val if ch.isdigit())
                if LangChainPlayer._is_valid_team_order(digits, team_size):
                    order = digits
            plan = str(obj.get("my_plan") or "").strip()
            win = str(obj.get("opp_win_condition") or "").strip()

        # Fallback: JSON failed — try a plain N-digit permutation scan for
        # the order only (mirrors the parent _parse_teampreview_response).
        if order is None:
            match = re.search(r"\b(\d{" + str(team_size) + r"})\b", raw)
            if match and LangChainPlayer._is_valid_team_order(
                match.group(1), team_size
            ):
                order = match.group(1)

        return order, {"my_plan": plan, "opp_win_condition": win}

    def choose_move(self, battle: AbstractBattle):
        """Route to LangGraph agent or fall back to existing logic."""
        # Reset LLM call counter at the start of each new battle
        if battle.battle_tag != self._last_battle_tag:
            self.llm_call_count = 0
            self.json_parse_failures = 0
            self.action_fallbacks = 0
            self.in_turn_prompt_tokens = 0
            self.in_turn_completion_tokens = 0
            self.graph_invocation_errors = 0
            self._last_battle_tag = battle.battle_tag
            # Preview may already have reset and populated the same battle's
            # memory accounting.  Preserve it; otherwise initialize here.
            if getattr(self, "_memory_service", None) is not None:
                self._begin_memory_battle(battle.battle_tag)
            else:
                self.memory_retrieval_attempts = 0
                self.memory_retrieval_errors = 0
                self.memory_telemetry_errors = 0
            # New battle → fresh memory (design D, EXP-049a). teampreview()
            # (EXP-050a) may have already created + seeded memory for this
            # battle with a win plan; keep it if present so the preview plan
            # carries into turn 1 instead of being overwritten.
            if battle.battle_tag not in self._battle_memory:
                self._battle_memory[battle.battle_tag] = BattleMemory()

        algo = self.prompt_algo

        # Route new algorithms through LangGraph
        if algo in ("react", "io_langchain", "cot_langchain"):
            return self._run_langgraph_agent(battle, algo)

        # All existing algorithms go through the original code path
        return super().choose_move(battle)

    @property
    def last_battle_memory_telemetry(self) -> dict:
        """Per-battle memory telemetry summary for the experiment JSON."""
        if self._memory_service is not None:
            try:
                return self._memory_service.per_battle_telemetry_summary()
            except Exception:
                return {}
        return {}

    def preview_status_for_battle(self, battle_tag: str) -> str:
        """Return the explicit teampreview result used for one battle."""
        return self._preview_status_by_battle.get(battle_tag, "missing")

    def preview_retry_for_battle(self, battle_tag: str) -> dict:
        """Return bounded empty-response retry telemetry for one battle."""
        return dict(self._preview_retry_by_battle.get(battle_tag, {}))

    def _next_decision_index(self, battle: AbstractBattle) -> int:
        """Advance the stable within-turn decision counter exactly once."""

        battle_tag = battle.battle_tag
        current_turn = battle.turn
        last_turn = self._last_decision_turn.get(battle_tag, -1)
        if current_turn != last_turn:
            self._decision_counts[battle_tag] = 0
            self._last_decision_turn[battle_tag] = current_turn
        else:
            self._decision_counts[battle_tag] = (
                self._decision_counts.get(battle_tag, 0) + 1
            )
        return self._decision_counts.get(battle_tag, 0)

    @staticmethod
    def _has_gimmick_choice(battle: AbstractBattle) -> bool:
        """Return whether a nominally single move still has a legal variant."""

        return bool(
            getattr(battle, "can_tera", False) or getattr(battle, "can_dynamax", False)
        )

    def _requires_gimmick_decision(self, battle: AbstractBattle) -> bool:
        """Keep the legacy fast path in off mode, but expose memory choices."""

        return self._memory_service is not None and self._has_gimmick_choice(battle)

    @staticmethod
    def _order_is_available_in_snapshot(order, snapshot) -> bool:
        """Fail closed on an action variant absent from the public legal set.

        ``snapshot is None`` is the memory-off path and deliberately preserves
        the pre-memory action behavior byte-for-byte.
        """

        if snapshot is None:
            return True
        from pokechamp.memory import action_to_id

        action_id = action_to_id(order)
        return bool(action_id and action_id in snapshot.available_actions)

    def _record_deterministic_memory_decision(
        self,
        battle: AbstractBattle,
        order: BattleOrder,
        reason: str,
    ) -> None:
        """Record a forced single legal action without invoking/retrieving memory.

        These choices intentionally remain behavior-identical to the legacy
        fast path.  They still need a public action transition for L4 episode
        extraction, but retrieved skills must not be credited with exposure
        when there was no choice for them to influence.
        """

        if self._memory_service is None:
            return
        try:
            from pokechamp.memory import (
                BattleMemoryContext,
                WorkingContext,
                action_to_id,
                build_memory_snapshot,
            )

            decision_index = self._next_decision_index(battle)
            short_term = self._battle_memory.get(battle.battle_tag)
            state = {
                "my_plan": str(getattr(short_term, "my_plan", "") or ""),
                "opp_win_condition": str(
                    getattr(short_term, "opp_win_condition", "") or ""
                ),
            }
            snapshot = build_memory_snapshot(
                battle,
                state,
                decision_index,
                battle_format=self.format,
                provenance=self._memory_service.provenance,
                experience_index=getattr(self._memory_service, "experience_index", 0),
            )
            mode = getattr(getattr(self._memory_service, "mode", None), "value", "")
            layers = getattr(
                getattr(self._memory_service, "layers", None), "value", "none"
            )
            context = BattleMemoryContext(
                working_context=WorkingContext(),
                rendered_context="",
                snapshot_id=snapshot.snapshot_id,
                decision_type=snapshot.decision_type,
                estimated_tokens=0,
                retrieved_estimated_tokens=0,
                retrieval_latency_ms=0.0,
                failopen=False,
                mode=mode,
                layers=layers,
                injected=False,
            )
            action_id = action_to_id(order)
            prompt_hash = hashlib.sha256(
                (
                    "deterministic-single-action-v1\0"
                    + snapshot.fingerprint()
                    + "\0"
                    + str(action_id or "")
                ).encode("utf-8")
            ).hexdigest()
            recorded = self._memory_service.record_decision(
                snapshot,
                context,
                action_chosen=action_id,
                legal_action_count=len(snapshot.available_actions),
                executed_action_id=action_id,
                action_legal=True,
                fallback_used=False,
                fallback_reason=reason,
                prompt_hash=prompt_hash,
                raw_action=action_id,
                parse_valid=True,
            )
            if recorded is False:
                self.memory_telemetry_errors += 1
            self._memory_service.per_battle_telemetry_accumulate(context)
        except Exception:
            self.memory_telemetry_errors += 1

    def _run_langgraph_agent(self, battle: AbstractBattle, algo: str) -> BattleOrder:
        """Run a LangGraph agent and return a BattleOrder."""
        # Create LocalSim (same as parent choose_move)
        sim = LocalSim(
            battle,
            self.move_effect,
            self.pokemon_move_dict,
            self.ability_effect,
            self.pokemon_ability_dict,
            self.item_effect,
            self.pokemon_item_dict,
            self.gen,
            self._dynamax_disable,
            self.strategy_prompt,
            format=self.format,
            prompt_translate=self.prompt_translate,
            enable_dynamic_flags=self.enable_dynamic_flags,
            enable_dynamic_calcs=self.enable_dynamic_calcs,
            enable_showdown_oracle=self.enable_showdown_oracle,
        )

        # Early exit: fainted active pokemon with only 1 switch
        if battle.active_pokemon:
            if battle.active_pokemon.fainted and len(battle.available_switches) == 1:
                order = BattleOrder(battle.available_switches[0])
                self._record_deterministic_memory_decision(
                    battle, order, "forced_single_switch"
                )
                return order
            elif (
                not battle.active_pokemon.fainted
                and len(battle.available_moves) == 1
                and len(battle.available_switches) == 0
                and not self._requires_gimmick_decision(battle)
            ):
                order = self.choose_max_damage_move(battle)
                self._record_deterministic_memory_decision(
                    battle, order, "single_legal_move"
                )
                return order
        elif (
            len(battle.available_moves) <= 1
            and len(battle.available_switches) == 0
            and not self._requires_gimmick_decision(battle)
        ):
            order = self.choose_max_damage_move(battle)
            self._record_deterministic_memory_decision(
                battle, order, "single_legal_action"
            )
            return order

        # Update strategy prompt on turn 1
        if battle.turn <= 1 and self.use_strat_prompt:
            self.strategy_prompt = sim.get_llm_system_prompt(
                self.format,
                self.llm,
                team_str=self.team_str,
                model="gpt-4o-2024-05-13",
            )

        # Build constraint prompt
        gimmick_output_format = ""
        if "pokellmon" not in self.ps_client.account_configuration.username:
            dynamax_option = (
                ' or {"dynamax":"<move_name>"}' if battle.can_dynamax else ""
            )
            tera_option = (
                ' or {"terastallize":"<move_name>"}' if battle.can_tera else ""
            )
            gimmick_output_format = f"{dynamax_option}{tera_option}"

        if battle.active_pokemon.fainted or len(battle.available_moves) == 0:
            constraint = 'Choose the most suitable pokemon to switch. Your output MUST be a JSON like: {"switch":"<switch_pokemon_name>"}\n'
        elif len(battle.available_switches) == 0:
            constraint = f'Choose the best action and your output MUST be a JSON like: {{"move":"<move_name>"}}{gimmick_output_format}\n'
        else:
            constraint = f'Choose the best action and your output MUST be a JSON like: {{"move":"<move_name>"}}{gimmick_output_format} or {{"switch":"<switch_pokemon_name>"}}\n'

        # Set battle context for tools
        weather = str(battle.weather) if battle.weather else None
        terrain = (
            str(battle.terrain)
            if hasattr(battle, "terrain") and battle.terrain
            else None
        )
        ctx = BattleContext(
            sim=sim,
            battle=battle,
            active_pokemon=battle.active_pokemon,
            opponent_pokemon=battle.opponent_active_pokemon,
            weather=weather,
            terrain=terrain,
        )
        set_battle_context(ctx)

        # Battle-scoped memory (design D, EXP-049a): refresh role analysis
        # and revealed observations each turn, then inject into state so
        # graph nodes (build_context) can reason over them.
        memory = self._battle_memory.get(battle.battle_tag)
        if memory is None:
            memory = BattleMemory()
            self._battle_memory[battle.battle_tag] = memory
        refresh_team_roles(memory, battle)
        update_opp_revealed(memory, battle)
        # EXP-051 plan resilience: detect own-KO/forced-switch since last turn
        # and flag my_plan as invalidated for a one-turn replan nudge. The
        # flag is consumed into state and reset by build_battle_state below.
        disrupted, disruption_reason = detect_plan_disruption(memory, battle)
        if disrupted:
            memory.plan_invalidated = True
            memory.replan_reason = disruption_reason or ""
        # EXP-050d: attach own pack (ability/item/EV/nature/IV) to own Pokemon so
        # the oracle (_pack_pokemon) and tools recover own-team info poke_env
        # does not surface. No-op in random/teamloader mode.
        self._overlay_own_pack(battle)

        # Build state
        state = build_battle_state(battle, sim, constraint, memory=memory)

        # decision_index: how many choose_move calls for this (battle, turn).
        # Computed unconditionally (NOT gated on logging) so the memory layer
        # can key on it even in no-logging runs, and the log callback reuses
        # the same value. Resets when the turn number changes.
        btag = battle.battle_tag
        current_turn = battle.turn
        decision_index = self._next_decision_index(battle)
        state["decision_index"] = decision_index

        # -- Bounded memory (L4/L5) injection, fail-open --
        # Retrieval is read-only and fully fail-open: any error, missing
        # store, or corrupt file yields an empty memory_context so the battle
        # never breaks. Off mode (no service) leaves the build_battle_state
        # defaults ("") untouched, so the prompt is byte-identical to the
        # no-memory baseline.
        snapshot = None
        mem_ctx = None
        if self._memory_service is not None:
            self.memory_retrieval_attempts += 1
            try:
                from pokechamp.memory import build_memory_snapshot

                snapshot = build_memory_snapshot(
                    battle,
                    state,
                    decision_index,
                    battle_format=self.format,
                    provenance=self._memory_service.provenance,
                    experience_index=getattr(
                        self._memory_service, "experience_index", 0
                    ),
                )
                mem_ctx = self._memory_service.retrieve(snapshot)
                state["memory_context"] = mem_ctx.rendered_context
                state["memory_telemetry"] = mem_ctx.telemetry()
            except Exception as e:
                self.memory_retrieval_errors += 1
                print(f"Memory retrieval error: {e}. Continuing without memory.")
                state["memory_context"] = ""
                state["memory_telemetry"] = {"failopen": True}

        prompt_hash = hashlib.sha256(
            "\n\0\n".join(
                str(state.get(key, ""))
                for key in (
                    "system_prompt",
                    "state_prompt",
                    "state_action_prompt",
                    "constraint_prompt",
                    "memory_context",
                    "my_plan",
                    "opp_win_condition",
                )
            ).encode("utf-8")
        ).hexdigest()

        def _record_memory_decision(
            order: BattleOrder,
            raw_action=None,
            *,
            action_legal: bool,
            fallback_used: bool,
            fallback_reason: str = "",
            parse_valid: Optional[bool] = None,
            action_source_response: str = "",
            action_parse_mode: str = "",
        ) -> None:
            """Persist the executed action after legality/fallback resolution."""

            if snapshot is None or mem_ctx is None:
                return
            try:
                from pokechamp.memory import action_to_id

                executed_action_id = action_to_id(order)
                legal_count = len(snapshot.available_actions)
                recorded = self._memory_service.record_decision(
                    snapshot,
                    mem_ctx,
                    action_chosen=(
                        json.dumps(raw_action, sort_keys=True)
                        if raw_action is not None
                        else None
                    ),
                    legal_action_count=legal_count,
                    executed_action_id=executed_action_id,
                    action_legal=action_legal,
                    fallback_used=fallback_used,
                    fallback_reason=fallback_reason,
                    prompt_hash=prompt_hash,
                    raw_action=raw_action,
                    parse_valid=parse_valid,
                    action_source_response=action_source_response,
                    action_parse_mode=action_parse_mode,
                )
                if recorded is False:
                    self.memory_telemetry_errors += 1
                self._memory_service.per_battle_telemetry_accumulate(mem_ctx)
            except Exception:
                self.memory_telemetry_errors += 1

        # Set up LLM logging callback if log_dir is configured
        callbacks = []
        log_callback = None
        if self.log_dir:
            log_callback = LLMLoggingCallback(
                log_dir=self.log_dir,
                battle_tag=btag,
                turn=current_turn,
                decision_index=decision_index,
            )
            callbacks.append(log_callback)

        def _accumulate_graph_usage(
            llm_calls: int,
            prompt_tokens: int,
            completion_tokens: int,
        ) -> None:
            """Commit one graph invocation's observed usage exactly once."""

            self.llm_call_count += llm_calls
            self.in_turn_prompt_tokens += prompt_tokens
            self.in_turn_completion_tokens += completion_tokens
            if hasattr(self.llm, "prompt_tokens"):
                self.llm.prompt_tokens += prompt_tokens
            if hasattr(self.llm, "completion_tokens"):
                self.llm.completion_tokens += completion_tokens

        # Run the graph
        graph = self._get_graph(algo)
        config = {"callbacks": callbacks} if callbacks else {}
        try:
            result = graph.invoke(state, config=config)
        except Exception as e:
            # A graph can fail after one or more provider responses have
            # already completed (for example, on a later tool/reasoning call).
            # Its result state is then discarded, so the durable callback is
            # the only authoritative account of those attempts and tokens.
            if log_callback is not None:
                _accumulate_graph_usage(
                    log_callback.call_count,
                    log_callback.prompt_tokens,
                    log_callback.completion_tokens,
                )
            print(f"LangGraph agent error: {e}. Falling back to max damage.")
            traceback.print_exc()
            self.graph_invocation_errors += 1
            self.json_parse_failures += 1
            self.action_fallbacks += 1
            fallback_order = self.choose_max_damage_move(battle)
            _record_memory_decision(
                fallback_order,
                None,
                action_legal=False,
                fallback_used=True,
                fallback_reason="graph_invocation_error",
            )
            return fallback_order

        # Accumulate LLM usage metrics from the graph result
        graph_prompt_tokens = result.get("total_prompt_tokens", 0)
        graph_completion_tokens = result.get("total_completion_tokens", 0)
        graph_llm_calls = (
            log_callback.call_count
            if log_callback is not None
            else result.get("llm_call_count", 0)
        )

        # Update player-level counters so the experiment script can read them
        _accumulate_graph_usage(
            graph_llm_calls,
            graph_prompt_tokens,
            graph_completion_tokens,
        )

        # Persist LLM-authored strategy state to battle memory (design D).
        # parse_action writes these from the agent JSON output; keep the
        # latest non-empty value so it carries across turns.
        # EXP-060 feedback B3: this is the SINGLE memory-write path for my_plan.
        # plan_reconcile revises my_plan in graph STATE; that revised value
        # reaches here via result["my_plan"] (the final state). We append a
        # plan_history audit entry only on an actual change (so empty output
        # never erases a plan, and a "keep" turn never spams history), and
        # bump plan_version to match the graph's count.
        new_win_condition = result.get("opp_win_condition")
        new_plan = result.get("my_plan")
        if new_win_condition:
            memory.opp_win_condition = new_win_condition
        if new_plan and new_plan != memory.my_plan:
            plan_status = (result.get("plan_status") or "keep").lower()
            memory.plan_history.append(
                {
                    "turn": battle.turn,
                    "source": (
                        "plan_reconcile"
                        if plan_status in ("revise", "abandon")
                        else "strategy_synthesis"
                    ),
                    "plan": new_plan,
                    "reason": result.get("plan_revision_reason", ""),
                    "status": plan_status,
                }
            )
            memory.my_plan = new_plan
            memory.plan_turn = battle.turn
            memory.plan_version = result.get("plan_version", memory.plan_version)

        # Parse result
        action = result.get("chosen_action")
        action_source_response = result.get("action_source_response")
        action_parse_mode = result.get("action_parse_mode")
        source_is_valid = isinstance(action_source_response, str) and bool(
            action_source_response
        )
        mode_is_valid = action_parse_mode in {"json", "prose"}
        if action is not None:
            order = action_to_battle_order(action, battle)
            if (
                order is not None
                and self._order_is_available_in_snapshot(order, snapshot)
                and source_is_valid
                and mode_is_valid
            ):
                if action_parse_mode == "json":
                    _record_memory_decision(
                        order,
                        action,
                        action_legal=True,
                        fallback_used=False,
                        parse_valid=True,
                        action_source_response=action_source_response,
                        action_parse_mode=action_parse_mode,
                    )
                else:
                    self.json_parse_failures += 1
                    self.action_fallbacks += 1
                    _record_memory_decision(
                        order,
                        None,
                        action_legal=True,
                        fallback_used=True,
                        fallback_reason="prose_action_fallback",
                        parse_valid=False,
                        action_source_response=action_source_response,
                        action_parse_mode=action_parse_mode,
                    )
                # Log the reasoning
                reasoning = result.get("reasoning", "")
                if reasoning:
                    self._send_thinking_message(battle, reasoning)
                return order

        # Fallback to max damage
        self.json_parse_failures += 1
        self.action_fallbacks += 1
        print("LangGraph agent returned no valid action. Using max damage.")
        fallback_order = self.choose_max_damage_move(battle)
        json_provenance_valid = (
            action_parse_mode == "json"
            and isinstance(action_source_response, str)
            and bool(action_source_response)
            and action is not None
        )
        _record_memory_decision(
            fallback_order,
            action if json_provenance_valid else None,
            action_legal=False,
            fallback_used=True,
            fallback_reason="invalid_or_missing_action",
            parse_valid=json_provenance_valid,
            action_source_response=(
                action_source_response if json_provenance_valid else ""
            ),
            action_parse_mode="json" if json_provenance_valid else "",
        )
        return fallback_order
