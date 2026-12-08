"""Regression floors for the shipped skill library (evals/skills_eval.py).

Floors sit at the measured baseline (2026-12-09), not above it: they catch
regressions, they do not claim quality the matcher doesn't have.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from evals.skills_eval import evaluate


SCENARIOS = {
    "Research the latest developments in autonomous robotics and prepare a report",
    "Analyze this PDF and extract the key findings",
    "Review this code and identify bugs",
    "Summarize this meeting transcript and list the action items",
    "Plan a complex multi-step task for migrating our database",
    "Analyze this CSV dataset and generate visualizations",
    "Compare research papers on diffusion transformers",
}


_EMBED = Path(__file__).resolve().parents[3] / "Model" / "embed" / "all-MiniLM-L6-v2-onnx"
SEMANTIC = (_EMBED / "model.onnx").exists()


@pytest.fixture(scope="module")
def report() -> dict:
    # The meaning-based stage needs the local MiniLM model; without it the
    # production matcher is lexical-only, which these floors also cover.
    return evaluate(semantic=SEMANTIC)


def test_library_loads_cleanly(report: dict) -> None:
    assert report["skills_loaded"] >= 15
    assert report["invalid"] == {}


def test_core_scenarios_select_correct_skills(report: dict) -> None:
    missed = {m["query"] for m in report["selection"]["misses"]} & SCENARIOS
    assert not missed


def test_selection_floors(report: dict) -> None:
    sel = report["selection"]
    assert sel["precision"] >= 0.95  # wrong skills are worse than no skill
    assert sel["recall"] >= 0.75


def test_everyday_requests_rarely_activate_skills(report: dict) -> None:
    assert report["false_activation"]["queries"] >= 50
    assert report["false_activation"]["rate"] <= 0.03


def test_context_overhead_fits_small_models(report: dict) -> None:
    # 2,400-char instruction budget + fence; SLM context is 4,096 tokens.
    assert report["context"]["max_prompt_chars"] <= 2600


def test_no_enforcement_violations(report: dict) -> None:
    assert report["enforcement"]["violations"] == []


@pytest.mark.skipif(not SEMANTIC, reason="local MiniLM embedding model not installed")
def test_heldout_semantic_floors(report: dict) -> None:
    """Held-out set #2 (never tuned on): baseline 2026-12-09 was 44% recall,
    100% precision, 0/35 false activations; lexical alone was 4%."""
    lex, prod = report["heldout"]["lexical"], report["heldout"]["production"]
    assert prod["recall"] >= 0.40
    assert prod["recall"] > lex["recall"]
    assert prod["precision"] >= 0.95
    assert prod["false_activations"] == []
