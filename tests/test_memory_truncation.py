"""Boundary truncation: line -> sentence -> drop, never mid-word.

``truncate_on_boundary`` and ``trim_hints`` keep the rendered context within a
token budget without ever splitting a word. A too-large hint is dropped and
the loop *continues* to consider later, smaller hints.
"""

from __future__ import annotations

from pokechamp.memory import estimate_tokens, truncate_on_boundary, trim_hints


# --------------------------------------------------------------------------- #
# truncate_on_boundary
# --------------------------------------------------------------------------- #
def test_truncate_at_line_boundary():
    text = "alpha\nbeta\ngamma"
    # char_budget 8 -> "alpha\nbe", last newline at 5 -> "alpha"
    assert truncate_on_boundary(text, max_tokens=2) == "alpha"


def test_truncate_at_sentence_boundary():
    text = "First. Second. Third."
    # char_budget 12 -> "First. Secon", sentence boundary after "First." -> "First."
    assert truncate_on_boundary(text, max_tokens=3) == "First."


def test_truncate_drops_when_no_boundary_in_budget():
    # No newline, no sentence punctuation within the budget -> drop, never
    # split "abcdefghij" mid-word.
    assert truncate_on_boundary("abcdefghij", max_tokens=1) == ""


def test_truncate_under_budget_is_identity():
    assert truncate_on_boundary("hello", max_tokens=10) == "hello"


def test_truncate_zero_budget_returns_empty():
    assert truncate_on_boundary("anything", max_tokens=0) == ""


def test_truncate_empty_text_returns_empty():
    assert truncate_on_boundary("", max_tokens=5) == ""


def test_truncate_result_never_ends_mid_word():
    # Any non-empty result ends at a clean boundary (newline or sentence end).
    for text, budget in [
        ("one line.\ntwo line.\nthree line.", 4),
        ("A sentence. Another. Yet another.", 5),
    ]:
        out = truncate_on_boundary(text, budget)
        if out:
            assert out.endswith("\n") or out.endswith((".", "!", "?"))


# --------------------------------------------------------------------------- #
# trim_hints — a dropped too-large hint does not stop later small hints
# --------------------------------------------------------------------------- #
def test_trim_hints_continues_past_dropped_huge_hint():
    huge = "word" * 200  # 800 chars, ~200 tokens, no boundary
    tiny = "ok."  # 3 chars
    kept, used = trim_hints((huge, tiny), token_budget=5)
    # huge cannot fit and cannot be truncated (no boundary) -> dropped;
    # the loop continues and keeps tiny.
    assert "ok." in kept
    assert used == estimate_tokens("ok.")


def test_trim_hints_truncates_huge_hint_when_boundary_allows():
    hint = "Go. Then a lot more overflow text that exceeds the small budget."
    kept, used = trim_hints((hint,), token_budget=3)  # 12-char budget
    # "Go." (3 chars) sits within budget at the sentence boundary.
    assert kept == ("Go.",)
    assert kept[0].endswith(".")
    assert used == estimate_tokens("Go.")


def test_trim_hints_fits_small_hints_intact():
    hints = ("a.", "b.", "c.")
    kept, used = trim_hints(hints, token_budget=10)
    assert tuple(kept) == hints
    assert used == sum(estimate_tokens(h) for h in hints)
