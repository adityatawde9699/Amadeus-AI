"""_strip_think_tags: remove chain-of-thought, never the answer itself."""

from __future__ import annotations

import pytest

from src.infra.llm.llama_cpp_adapter import _strip_think_tags


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("<think>user wants x</think>\nThe answer is 4.", "The answer is 4."),
        ("reasoning here\n</think>\nParis.", "Paris."),
        ("Let me think about this.\n\nParis is the capital.", "Paris is the capital."),
        ("Okay, the user asks for a capital.\n\nParis.", "Paris."),
        ("1.  **Analyze:** the user wants a city.\n\n2.  **Draft:** Paris.\n\nParis.", "Paris."),
        ("1. The user wants a city\n2. I need to answer\nParis.", "Paris."),
        ("<think>only thoughts</think>", ""),
    ],
)
def test_strips_reasoning(raw: str, expected: str) -> None:
    assert _strip_think_tags(raw) == expected


def test_keeps_numbered_bold_headings() -> None:
    report = (
        "1. **Title**\nBattery comparison\n\n2. **Summary**\nA is denser.\n\n"
        "3. **Findings**\n- A: 410 Wh/kg\n- B: 3000 cycles"
    )
    assert _strip_think_tags(report) == report


def test_keeps_later_paragraphs_that_look_like_preambles() -> None:
    answer = (
        "Here are the steps.\n\nFirst, back up the database.\n\n"
        "I will need your password for step 3.\n\n1. Check the cable\n2. Restart"
    )
    out = _strip_think_tags(answer)
    for kept in ("First, back up the database.", "I will need your password", "1. Check the cable"):
        assert kept in out


def test_never_erases_a_whole_answer() -> None:
    assert _strip_think_tags("Sure, here you go: 42") == "Sure, here you go: 42"
