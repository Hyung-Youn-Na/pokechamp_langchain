"""Token-ceiling contract: the rendered memory context never exceeds bounds.

Hard ceiling 600 tokens; per-decision-type budgets (normal_move 300, other
150) applied to the *rendered* context (hints + section headers). L4 episodes
capped at 3, L5 skills capped at 3.
"""

from __future__ import annotations

from pathlib import Path

from .memory_helpers import (
    make_episode,
    make_guide,
    make_skill,
    make_snapshot,
    write_store,
)

from pokechamp.memory import (
    DECISION_TOKEN_BUDGETS,
    EpisodeStore,
    GuideStore,
    MEMORY_TOTAL_TOKEN_CEILING,
    SkillStore,
    estimate_tokens,
    open_read_only_memory_service,
    query_for_decision,
    render_memory_context,
)

CEILING = MEMORY_TOTAL_TOKEN_CEILING


def _open(store_dir):
    service, _hash = open_read_only_memory_service(
        store_dir,
        telemetry_dir=None,
        git_commit="t",
        experiment_id="t",
        model="t",
        prompt_algo="react",
        source="seed",
    )
    return service


# --------------------------------------------------------------------------- #
# count caps: L4 <= 3, L5 <= 3 (short hints so nothing is trimmed)
# --------------------------------------------------------------------------- #
def test_l4_and_l5_caps_enforced(tmp_path):
    skills = [
        make_skill(skill_id=f"sk-{i}", name=f"S{i}", content="short hint.")
        for i in range(6)
    ]
    episodes = [
        make_episode(episode_id=f"ep-{i}", timestamp=1754294400.0 + i) for i in range(6)
    ]
    write_store(
        str(tmp_path),
        skills=skills,
        guides=[make_guide()],
        episodes=episodes,
    )
    service = _open(str(tmp_path))
    ctx = service.retrieve(make_snapshot(turn=20))
    assert len(ctx.working_context.skill_ids) <= 3
    assert len(ctx.working_context.episode_ids) <= 3
    # L5 has three slots. L4 shares three slots across one guide + episodes.
    assert len(ctx.working_context.skill_ids) == 3
    assert ctx.working_context.guide_id is not None
    assert len(ctx.working_context.episode_ids) == 2
    assert len(ctx.working_context.episode_ids) + 1 == 3


# --------------------------------------------------------------------------- #
# hard ceiling + decision-type budget on the RENDERED context
# --------------------------------------------------------------------------- #
def _oversize_store(tmp_path):
    long = "Do not break tempo. " * 130  # ~2600 chars (~650 tokens) per hint
    skills = [
        make_skill(
            skill_id=f"big-sk-{i}",
            name=f"BigSkill{i}",
            category="general",
            content=long,
            usage_count=0,  # exploration bonus -> selected
        )
        for i in range(6)
    ]
    write_store(str(tmp_path), skills=skills)
    return _open(str(tmp_path))


def test_rendered_context_within_hard_ceiling(tmp_path):
    service = _oversize_store(tmp_path)
    ctx = service.retrieve(make_snapshot(turn=20))
    assert estimate_tokens(ctx.rendered_context) <= CEILING
    assert ctx.estimated_tokens <= CEILING
    assert ctx.estimated_tokens == estimate_tokens(ctx.rendered_context)


def test_hard_ceiling_binds_when_requested_budget_is_larger(tmp_path):
    _oversize_store(tmp_path)
    root = Path(tmp_path)
    working = query_for_decision(
        make_snapshot(turn=20),
        EpisodeStore(str(root / "episodes.jsonl"), read_only=True),
        GuideStore(str(root / "guides.json"), read_only=True),
        SkillStore(str(root / "skills.json"), read_only=True),
        token_budget=CEILING * 2,
    )
    assert estimate_tokens(render_memory_context(working)) <= CEILING


def test_normal_move_decision_budget_binds(tmp_path):
    service = _oversize_store(tmp_path)
    ctx = service.retrieve(make_snapshot(decision_type="normal_move", turn=20))
    budget = DECISION_TOKEN_BUDGETS["normal_move"]
    assert ctx.estimated_tokens <= budget


def test_other_decision_budget_is_tighter(tmp_path):
    service = _oversize_store(tmp_path)
    ctx = service.retrieve(make_snapshot(decision_type="other", turn=20))
    budget = DECISION_TOKEN_BUDGETS["other"]
    assert ctx.estimated_tokens <= budget
    assert budget < DECISION_TOKEN_BUDGETS["normal_move"]


def test_team_preview_has_a_bounded_evolved_memory_budget():
    assert DECISION_TOKEN_BUDGETS["lead"] == 300
    assert DECISION_TOKEN_BUDGETS["lead"] <= MEMORY_TOTAL_TOKEN_CEILING


def test_empty_store_yields_zero_tokens(tmp_path):
    write_store(str(tmp_path))
    service = _open(str(tmp_path))
    ctx = service.retrieve(make_snapshot())
    assert ctx.rendered_context == ""
    assert ctx.estimated_tokens == 0
    assert ctx.is_empty


def test_truncation_never_leaves_orphan_header(tmp_path):
    # A hint with an early sentence boundary is kept (truncated there); the
    # rendered context must end on a hint body, never a dangling header.
    content = "Keep this short. " + "x" * 5000
    skills = [make_skill(skill_id="huge", content=content, usage_count=0)]
    write_store(str(tmp_path), skills=skills)
    service = _open(str(tmp_path))
    ctx = service.retrieve(make_snapshot(decision_type="other", turn=20))
    assert estimate_tokens(ctx.rendered_context) <= CEILING
    if ctx.rendered_context:
        body = ctx.rendered_context.rstrip()
        for header in ("## Skills", "## Matchup Guide", "## Past Experience"):
            assert not body.endswith(header)
