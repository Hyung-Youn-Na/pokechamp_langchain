# Repository Guidelines

This is a **LangChain/LangGraph fork of PokéChamp** layered on top of the original ICML '25 battle-agent codebase. It keeps the original battle engine and LLM/minimax layer intact and adds a new `LangChainPlayer`/`LangGraph` agent layer.

## Project Structure

```
pokechamp/           # LLM player layer: prompts, backends, minimax, data cache
  agents/            # LangGraph workflows: react, io_langchain, cot_langchain
  langchain_backend.py, langchain_player.py  # new LangChain/LangGraph entry points
poke_env/            # Battle engine (LLM-independent): Showdown protocol, state, LocalSim
bayesian/            # Bayesian opponent prediction
bots/                # Custom bots: <name>_bot.py → bot name <name>, inherits LLMPlayer
scripts/battles/     # local_1v1.py, local_1v1_langchain.py, human_agent_1v1.py, showdown_ladder.py
scripts/evaluation/  # Cross-evaluation with WHR
scripts/training/    # Dataset processing
tests/               # Pytest suite (markers: bayesian, moves, teamloader, oracle, slow)
pokemon-showdown/    # Vendored Showdown server (do not modify)
common.py            # Bot registry, canonical prompt_algos list, random seeds
```

## Build / Dependency Commands

- Use **uv** (Python 3.10+). Non-interactive shells may not have `~/.local/bin` on `PATH`; add `export PATH="$HOME/.local/bin:$PATH"` if `uv` is missing.
- `uv sync` prunes extras. To keep all optional groups installed, run them in a single command:
  ```sh
  uv sync --extra langchain --extra dev   # base + LangGraph + lint/typecheck
  ```
- Running only `uv sync` later will remove the `langchain`/`dev` extras.

## Running Battles

A local Pokémon Showdown server on **port 8000** is required:

```sh
# clone jakegrigsby/pokemon-showdown, npm install, copy config/config-example.js → config/config.js,
# then node pokemon-showdown start --no-security
```

### Legacy entry point (`local_1v1.py` is a symlink to `scripts/battles/local_1v1.py`)

```sh
uv run python local_1v1.py --player_name pokechamp --opponent_name abyssal
uv run python local_1v1.py --player_prompt_algo minimax --player_backend gpt-4o --opponent_name abyssal
```

### LangGraph entry point

```sh
uv run python scripts/battles/local_1v1_langchain.py \
  --player_prompt_algo react --player_backend gemini-2.5-flash --opponent_name abyssal
```

### Other runners

```sh
uv run python run_with_timeout_vgc.py --continuous --max-concurrent 2
uv run python scripts/evaluation/evaluate_gen9ou.py
uv run python scripts/battles/showdown_ladder.py --USERNAME $USER --PASSWORD $PASS
```

## Prompt Algorithms

- Legacy (`common.prompt_algos`): `io`, `sc`, `cot`, `tot`, `minimax`, `heuristic`, `max_power`, `one_step`, `random`, `mcp`.
- LangGraph-only (use `local_1v1_langchain.py`): `react`, `io_langchain`, `cot_langchain`.
- `LangChainPlayer` delegates legacy algos back to `LLMPlayer.choose_move()`, so existing behavior is preserved.

## LLM Backend Dispatch

`--player_backend` string selects both player class and required env var (logic in `pokechamp/llm_player.py`):

- Native (no `provider/` prefix): bare `gpt-*` → `GPTPlayer` (`OPENAI_API_KEY`); any string containing `gemini` → `GeminiPlayer` (`GEMINI_API_KEY`, `google/` prefix ignored); `ollama/*` → `OllamaPlayer` (`OLLAMA_API_KEY` for Ollama Cloud, none for local daemon); `vllm/*`, `featherless/*` → own players.
- OpenRouter (`provider/` slug, except Gemini): routes to `OpenRouterPlayer` (`OPENROUTER_API_KEY`). Anthropic has no native backend; use `anthropic/claude-*` via OpenRouter.
- LangChain backend (`local_1v1_langchain.py`): uses **colon** specs `provider:model` (e.g. `openai:gpt-4o`, `google_genai:gemini-2.5-flash`, `ollama:glm-5.1:cloud`, `openrouter:anthropic/claude-sonnet-4-5`) — different from the legacy slash syntax.
- API keys are loaded from `.env` (see `.env.example`). Never commit `passwords.json`, `passwords_vgc.json`, or `.env`.

## Testing

```sh
uv run pytest tests/                              # all tests
uv run pytest tests/ -m bayesian                    # by marker (also: moves, teamloader, oracle, slow)
uv run pytest tests/test_move_normalization.py::TestClass::test_method   # single test
```

Important pytest caveats:

- Always pass an explicit test path. Bare `uv run pytest` scans the entire repo, including `backups/` (old experiment snapshots with stray test files), and aborts on collection errors.
- `pytest.ini` uses `[tool:pytest]`, which `pytest.ini` does not fully parse, so only `slow`, `integration`, `bayesian`, `moves`, `teamloader` actually register; `--strict-markers` and `asyncio_mode=auto` do not apply. Marks like `asyncio` and `oracle` warn but still work for `-m` selection.
- Async-marked tests currently fail because `pytest-asyncio` is not installed (only `anyio` is present). Sync tests (e.g. `-m moves`) run fine.
- `oracle` tests additionally require building the Node oracle worker.

## Lint / Typecheck

```sh
uv run black .
uv run flake8 .
uv run mypy .
```

- Black line length is 88 (set in `pyproject.toml`).
- `mypy .` currently fails on duplicate modules under `backups/code_state/...` unless `backups/` is excluded. Run on specific packages when needed.

## Coding & Workflow Conventions

- Format: Black (88), lint flake8, typecheck mypy.
- New custom bot: create `bots/<name>_bot.py`, inherit `LLMPlayer`; auto-registered via `common.get_available_bots()` and becomes a valid `--player_name`/`--opponent_name`.
- New LLM backend: follow the `pokechamp/gpt_player.py` interface.
- `poke_env/` is LLM-independent; do not introduce `pokechamp` imports there.
- `pokemon-showdown/` is vendored — do not modify upstream code.
- Commits: `<type>: <description>` (`feat`, `fix`, `clean`). Keep atomic.
- This repo has no `.git/` at the workspace root (the vendored `pokemon-showdown/` is itself a git submodule-like checkout). The `local_1v1.py` experiment hooks import `_experiment_meta` from `scripts/battles/` and write per-run patches/JSON into `battle_log/` and `.temp/experiments/`.

## Fork-Specific Experiment Features

`local_1v1.py` records per-battle metrics and writes a per-run dirty patch + JSON metadata. Optional flags:

- `--enable_dynamic_flags` — dynamic move flag annotations in prompts.
- `--enable_dynamic_calcs` — dynamic type/power/priority calculations (requires `--enable_dynamic_flags`).
- `--enable_showdown_oracle` — Showdown oracle for move-outcome prediction (requires Node.js).
- `--enable_llm_lead_selection` — LLM-based lead selection during team preview.
- `--team_mode fixed --team_manifest PATH` — deterministic manifest-driven teams for isolating metric deltas.

See `CLAUDE.md` and `experiment-context.md` for deeper fork context.
