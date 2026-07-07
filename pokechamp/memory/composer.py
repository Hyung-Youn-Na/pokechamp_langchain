"""Render a ``WorkingContext`` into the ``memory_context`` prompt string.

Order follows AgenticSTS (memory → state): L5 skills first, then L4
matchup guide and past experience (episodes). An empty WorkingContext
renders to ``""`` so that, when prepended to the state prompt, the
off / empty-retrieval case is byte-identical to the no-memory baseline.
"""

from __future__ import annotations

from .models import WorkingContext

# Section header order (L5 first, then L4).
_SECTIONS = (
    ("## Skills", "skill_hints"),
    ("## Matchup Guide", "matchup_guide_hints"),
    ("## Past Experience", "episode_hints"),
    ("## Short-Term", "short_term_hints"),
)


def format_working_context(wc: WorkingContext) -> str:
    """Group hints under section headers; ``""`` when everything is empty."""
    parts = []
    for header, attr in _SECTIONS:
        hints = getattr(wc, attr)
        if hints:
            parts.append(header + "\n" + "\n".join(hints))
    return "\n\n".join(parts)


def render_memory_context(wc: WorkingContext) -> str:
    """Full memory context string, or ``""`` when there is nothing to say.

    A trailing blank-line separator is appended so the memory block is
    visually separated from the state prompt that follows it.
    """
    body = format_working_context(wc)
    if not body:
        return ""
    return body + "\n\n"


__all__ = ["format_working_context", "render_memory_context"]
