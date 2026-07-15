"""Deterministic typed retrieval (no embeddings, no jitter).

Adapts AgenticSTS's categorical retrieval: classify the decision → query
only the matching store by categorical key → score → budget → dedup →
truncate at a boundary. Scoring is fully deterministic: AgenticSTS's
``random.uniform`` jitter is replaced by an explicit ``(score, priority,
id)`` tie-break so the same snapshot always yields the same context.
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import List, Optional, Tuple

from .composer import render_memory_context
from .config import (
    DECISION_TOKEN_BUDGETS,
    EPISODE_MIN_RELEVANCE,
    EPISODE_RECENCY_HALF_LIFE_EXPERIENCES,
    GUIDE_CONFIDENCE_THRESHOLD,
    L4_MAX_ITEMS,
    L5_MAX_ITEMS,
    MEMORY_TOTAL_TOKEN_CEILING,
    MemoryLayers,
    TOKEN_CHARS_PER_TOKEN,
)
from .models import BattleEpisode, BattleMemorySnapshot, WorkingContext

_SENTENCE_BOUNDARY = re.compile(r"[.!?](?=\s|$)")


# --------------------------------------------------------------------------- #
# token estimation + boundary truncation
# --------------------------------------------------------------------------- #
def estimate_tokens(text: str) -> int:
    return len(text) // TOKEN_CHARS_PER_TOKEN


def _last_sentence_boundary(s: str) -> int:
    matches = list(_SENTENCE_BOUNDARY.finditer(s))
    if matches:
        return matches[-1].end()
    return -1


def truncate_on_boundary(text: str, max_tokens: int) -> str:
    """Truncate *text* at a line → sentence → word → drop boundary.

    Never splits mid-word: if no newline or sentence boundary falls within
    the budget, the text is dropped entirely rather than cut mid-token.
    """
    if max_tokens <= 0 or not text:
        return ""
    char_budget = max_tokens * TOKEN_CHARS_PER_TOKEN
    if len(text) <= char_budget:
        return text
    truncated = text[:char_budget]
    nl = truncated.rfind("\n")
    if nl > 0:
        return truncated[:nl].rstrip()
    sent = _last_sentence_boundary(truncated)
    if sent > 0:
        return truncated[:sent].rstrip()
    word = truncated.rfind(" ")
    if word > 0:
        return truncated[:word].rstrip()
    return ""  # no boundary in budget → drop, never mid-word


def trim_hints(
    hints: Tuple[str, ...], token_budget: int
) -> Tuple[Tuple[str, ...], int]:
    """Greedily keep hints that fit ``token_budget``, truncating at boundaries.

    A hint that does not fit is truncated to the remaining budget; if
    truncation yields nothing it is dropped and the loop *continues* to
    consider later (possibly smaller) hints rather than breaking.
    """
    kept: List[str] = []
    used = 0
    for h in hints:
        remaining = token_budget - used
        if remaining <= 0:
            break
        if estimate_tokens(h) <= remaining:
            kept.append(h)
            used += estimate_tokens(h)
        else:
            t = truncate_on_boundary(h, remaining)
            if t:
                kept.append(t)
                used += estimate_tokens(t)
            # else: drop this hint, continue to the next
    return tuple(kept), used


# --------------------------------------------------------------------------- #
# key parsing (for episode scoring) — counterpart to keys.py builders
# --------------------------------------------------------------------------- #
def _directed_pair(matchup_key: str) -> Tuple[str, str]:
    head = matchup_key.split("@", 1)[0]
    ours = ""
    opp = ""
    for part in head.split("|"):
        if part.startswith("ours:"):
            ours = part[len("ours:") :]
        elif part.startswith("opp:"):
            opp = part[len("opp:") :]
    return ours, opp


def _team_species(team_key: str) -> frozenset:
    head = team_key.split("@", 1)[0]
    if head.startswith("team:"):
        head = head[len("team:") :]
    return frozenset(s for s in head.split("+") if s)


def _team_overlap(ep_team_key: str, snap_team_key: str) -> float:
    a = _team_species(ep_team_key)
    b = _team_species(snap_team_key)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _normalized_species_set(values) -> frozenset[str]:
    from .keys import normalize_species

    if not isinstance(values, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(
        slug for slug in (normalize_species(str(value)) for value in values) if slug
    )


def _preview_roster_relevance(
    ep: BattleEpisode, snapshot: BattleMemorySnapshot
) -> float:
    """Roster Jaccard against preview decision segments only."""

    snap_own = _normalized_species_set(snapshot.preview_own_species)
    snap_opp = _normalized_species_set(snapshot.preview_opponent_species)
    if not snap_own or not snap_opp:
        return 0.0
    best = 0.0
    for segment in ep.decision_segments:
        public = segment.public_snapshot
        if not isinstance(public, dict) or public.get("decision_type") != "lead":
            continue
        ep_own = _normalized_species_set(public.get("preview_own_species"))
        ep_opp = _normalized_species_set(public.get("preview_opponent_species"))
        if not ep_own or not ep_opp:
            continue
        intersection = len(snap_own & ep_own) + len(snap_opp & ep_opp)
        union = len(snap_own | ep_own) + len(snap_opp | ep_opp)
        if union:
            best = max(best, intersection / union)
    return best


def _episode_relevance(ep: BattleEpisode, snapshot: BattleMemorySnapshot) -> float:
    """Typed relevance before importance/recency weighting."""
    if ep.battle_format != snapshot.battle_format:
        return 0.0
    if snapshot.decision_type == "lead":
        return _preview_roster_relevance(ep, snapshot)
    episode_keys = {ep.matchup_key}
    episode_keys.update(
        segment.matchup_key for segment in ep.decision_segments if segment.matchup_key
    )
    rel = 1.0 if snapshot.matchup_key in episode_keys else 0.0
    if rel == 0.0:
        snap_ours, snap_opp = _directed_pair(snapshot.matchup_key)
        for key in episode_keys:
            ep_ours, ep_opp = _directed_pair(key)
            if snap_opp and ep_opp == snap_opp:
                rel = max(rel, 0.35)
            if snap_ours and ep_ours == snap_ours:
                rel = max(rel, 0.15)
    rel += min(
        0.6, 0.3 * _team_overlap(ep.opponent_team_key, snapshot.opponent_team_key)
    )
    return rel


def _score_episode(
    ep: BattleEpisode,
    snapshot: BattleMemorySnapshot,
    relevance: Optional[float] = None,
) -> float:
    """relevance × importance × experience-index recency."""
    rel = _episode_relevance(ep, snapshot) if relevance is None else relevance
    importance = 1.5 if ep.won else 1.0
    age = max(0, snapshot.experience_index - ep.experience_index)
    recency = 0.5 ** (age / EPISODE_RECENCY_HALF_LIFE_EXPERIENCES)
    return rel * importance * recency


# --------------------------------------------------------------------------- #
# decision type → AgenticSTS-style category
# --------------------------------------------------------------------------- #
def decision_type_to_category(decision_type: str) -> str:
    return {
        "lead": "lead",
        "normal_move": "combat",
        "forced_switch": "combat",
        "pivot_reselect": "combat",
        "other": "general",
    }.get(decision_type, "general")


# --------------------------------------------------------------------------- #
# hint formatting (compact bullets; composer adds section headers)
# --------------------------------------------------------------------------- #
def _skill_hint(skill) -> str:
    return f"- **{skill.name}**: {skill.policy or skill.content}"


def _guide_hint(guide) -> str:
    return f"- {guide.mechanic_summary}"


def _episode_hint(ep: BattleEpisode) -> str:
    opp = (
        ep.public_snapshot_summary.get("revealed_opponent_species")
        or ep.public_snapshot_summary.get("opp_revealed_species")
        or []
    )
    opp_str = "+".join(str(s) for s in opp) or "?"
    outcome = "Win" if ep.won else "Loss"
    head = f"- {outcome} in {ep.turns}t vs {opp_str} ({ep.terminal_reason or 'end'})"
    if not ep.decision_segments:
        return head
    lines = [head]
    for segment in ep.decision_segments[:3]:
        action = segment.actual_action_id or segment.proposed_action_id or "unknown"
        detail = f"  - T{segment.turn}: chose {action}"
        if segment.mistake:
            detail += f"; mistake: {segment.mistake}"
        if segment.correction:
            detail += f"; correction: {segment.correction}"
        elif segment.next_public_snapshot:
            detail += "; observed next public state"
        lines.append(detail + ".")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# working-context trimming (priority: episode → short_term → guide → skill)
# --------------------------------------------------------------------------- #
def trim_working_context(
    wc: WorkingContext, ceiling: int = MEMORY_TOTAL_TOKEN_CEILING
) -> WorkingContext:
    """Trim a WorkingContext to ``ceiling`` tokens, lowest-priority first.

    Priority order (lowest first → trimmed first): episode, short_term,
    matchup_guide, skill. Hints are dropped from each field's tail (lowest
    in-field score) before moving up a priority level; a single oversize
    hint is boundary-truncated. ID/score tuples are re-aligned to the
    surviving hint lengths so telemetry stays consistent.
    """
    if wc.estimated_tokens() <= ceiling:
        return wc
    ep_h = list(wc.episode_hints)
    st_h = list(wc.short_term_hints)
    mg_h = list(wc.matchup_guide_hints)
    sk_h = list(wc.skill_hints)
    buckets = [("ep", ep_h), ("st", st_h), ("mg", mg_h), ("sk", sk_h)]

    def total() -> int:
        return sum(estimate_tokens(h) for _, hs in buckets for h in hs)

    # Pass 1: drop lowest-priority tail hints until <= ceiling.
    idx = 0
    while total() > ceiling and idx < len(buckets):
        if sum(len(hints) for _, hints in buckets) <= 1:
            break
        _, hs = buckets[idx]
        if hs:
            hs.pop()
        else:
            idx += 1

    # Pass 2: a single remaining hint may still exceed the ceiling.
    if total() > ceiling:
        for _, hs in buckets:
            for i in range(len(hs) - 1, -1, -1):
                if total() <= ceiling:
                    break
                others = total() - estimate_tokens(hs[i])
                t = truncate_on_boundary(hs[i], ceiling - others)
                if t:
                    hs[i] = t
                else:
                    hs.pop(i)
            if total() <= ceiling:
                break

    # Re-align ID/score tuples to surviving hint lengths.
    return replace(
        wc,
        episode_hints=tuple(ep_h),
        short_term_hints=tuple(st_h),
        matchup_guide_hints=tuple(mg_h),
        skill_hints=tuple(sk_h),
        episode_ids=tuple(wc.episode_ids)[: len(ep_h)],
        episode_scores=tuple(wc.episode_scores)[: len(ep_h)],
        skill_ids=tuple(wc.skill_ids)[: len(sk_h)],
        skill_scores=tuple(wc.skill_scores)[: len(sk_h)],
        guide_id=wc.guide_id if mg_h else None,
        guide_score=wc.guide_score if mg_h else 0.0,
    )


def _fit_rendered(wc: WorkingContext, ceiling: int) -> WorkingContext:
    """Trim ``wc`` until the *rendered* context fits ``ceiling`` tokens.

    ``trim_working_context`` bounds the hint text; the rendered context adds
    section headers, so this re-trims against the actual rendered size until
    ``estimate_tokens(render_memory_context(wc)) <= ceiling``. Converges in a
    few iterations (trimming can empty a section, changing header overhead).
    """
    if ceiling <= 0:
        return WorkingContext()
    for _ in range(10):
        rendered_tok = estimate_tokens(render_memory_context(wc))
        if rendered_tok <= ceiling or wc.estimated_tokens() == 0:
            return wc
        hint_tok = wc.estimated_tokens()
        header_tok = max(0, rendered_tok - hint_tok)
        target_hints = max(0, ceiling - header_tok)
        if target_hints >= hint_tok:
            return wc  # cannot shrink further without dropping all hints
        wc = trim_working_context(wc, ceiling=target_hints)
    return wc


# --------------------------------------------------------------------------- #
# query_for_decision — the single retrieval entry point
# --------------------------------------------------------------------------- #
def query_for_decision(
    snapshot: BattleMemorySnapshot,
    episode_store,
    guide_store,
    skill_store,
    token_budget: Optional[int] = None,
    layers: "MemoryLayers | str" = MemoryLayers.BOTH,
    min_episode_relevance: float = EPISODE_MIN_RELEVANCE,
) -> WorkingContext:
    """Assemble a ``WorkingContext`` for one decision (deterministic)."""
    layers = MemoryLayers.parse(layers)
    if token_budget is None:
        token_budget = DECISION_TOKEN_BUDGETS.get(
            snapshot.decision_type, DECISION_TOKEN_BUDGETS["other"]
        )

    # --- L5 skills ---
    category = decision_type_to_category(snapshot.decision_type)
    skill_matches = (
        skill_store.query(snapshot, category=category, limit=L5_MAX_ITEMS)
        if layers.includes_l5
        else []
    )
    skill_hints = tuple(_skill_hint(s) for s, _ in skill_matches)
    skill_ids = tuple(s.skill_id for s, _ in skill_matches)
    skill_scores = tuple(round(sc, 4) for _, sc in skill_matches)

    # --- L4 guide (exact matchup, confidence >= threshold) ---
    guide = guide_store.get(snapshot.matchup_key) if layers.includes_l4 else None
    guide_id: Optional[str] = None
    guide_score = 0.0
    guide_hints: Tuple[str, ...] = ()
    if (
        guide is not None
        and guide.battle_format == snapshot.battle_format
        and guide.confidence >= GUIDE_CONFIDENCE_THRESHOLD
    ):
        guide_id = guide.guide_id
        guide_score = guide.confidence
        guide_hints = (_guide_hint(guide),)

    # --- L4 episodes (same format, scored by matchup/team/recency) ---
    raw_eps = (
        episode_store.query(battle_format=snapshot.battle_format, limit=None)
        if layers.includes_l4
        else []
    )
    # Apply the calibrated relevance gate across the complete eligible store
    # before recency/importance scoring and top-k selection.
    relevant = []
    for ep in raw_eps:
        relevance = _episode_relevance(ep, snapshot)
        if relevance >= min_episode_relevance:
            relevant.append((ep, relevance))
    scored = [
        (ep, _score_episode(ep, snapshot, relevance)) for ep, relevance in relevant
    ]
    scored.sort(key=lambda kv: (-kv[1], kv[0].episode_id))
    # The L4 cap is shared by the exact guide and episode exemplars.
    remaining_l4_slots = max(0, L4_MAX_ITEMS - len(guide_hints))
    top_eps = scored[:remaining_l4_slots]
    episode_hints = tuple(_episode_hint(ep) for ep, _sc in top_eps)
    episode_ids = tuple(ep.episode_id for ep, _sc in top_eps)
    episode_scores = tuple(round(sc, 4) for _, sc in top_eps)

    wc = WorkingContext(
        skill_hints=skill_hints,
        matchup_guide_hints=guide_hints,
        short_term_hints=(),
        episode_hints=episode_hints,
        skill_ids=skill_ids,
        episode_ids=episode_ids,
        guide_id=guide_id,
        skill_scores=skill_scores,
        episode_scores=episode_scores,
        guide_score=round(guide_score, 4),
    )

    # Bound the *rendered* context to the per-decision budget, then to the
    # hard ceiling. Fitting on the rendered size (hints + section headers)
    # guarantees the injected memory never exceeds the token contract.
    wc = _fit_rendered(wc, token_budget)
    wc = _fit_rendered(wc, MEMORY_TOTAL_TOKEN_CEILING)
    return wc


__all__ = [
    "estimate_tokens",
    "truncate_on_boundary",
    "trim_hints",
    "trim_working_context",
    "query_for_decision",
    "decision_type_to_category",
]
