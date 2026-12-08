"""Meaning-based matching with a deterministic fake embedder (no model)."""

from __future__ import annotations

import hashlib
from typing import Any

import numpy as np

from src.app.services.skills.semantic import NONE_CLASS, SemanticSkillIndex
from tests.skills.conftest import Env, write_skill


class BagOfWordsEmbedder:
    """Hashing bag-of-words: similar words → similar vectors. Deterministic."""

    dim = 256

    def encode(self, texts: list[str], **_: Any) -> Any:
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for i, text in enumerate(texts):
            for word in text.lower().replace(",", " ").split():
                h = int(hashlib.sha256(word.encode()).hexdigest(), 16)
                out[i, h % self.dim] += 1.0
            norm = np.linalg.norm(out[i])
            if norm:
                out[i] /= norm
        return out


EVERYDAY = [
    "open spotify",
    "what's the weather today",
    "set a timer for ten minutes",
    "turn the volume up",
    "what time is it",
    "add milk to my shopping list",
    "launch firefox",
    "how much battery is left",
    "tell me a joke",
    "search the web for pizza",
    "what's the bitcoin price",
    "take a screenshot",
]


def _library(env: Env) -> None:
    write_skill(
        env.core,
        "web-research",
        "Researches a topic on the web with cited sources.",
        sidecar={
            "triggers": ["find sources"],
            "examples": [
                "look into lab grown meat developments and cite your sources",
                "overview of drought policy developments with references and links",
                "investigate heat pump adoption developments and link the articles",
            ],
        },
    )
    write_skill(
        env.core,
        "summarization",
        "Summarizes long text.",
        sidecar={
            "triggers": ["summarize this"],
            "examples": [
                "give me the short version of this article text",
                "condense this long message into key points",
                "shorten this text into a few bullet points",
            ],
        },
    )
    write_skill(
        env.installed,
        "community-skill",
        "Anything at all.",
        sidecar={"examples": ["investigate developments and cite sources links"]},
    )
    env.refresh()
    env.registry.set_enabled("community-skill", True)


def _attach(env: Env, **kw: float) -> SemanticSkillIndex:
    embedder = BagOfWordsEmbedder()
    env.matcher.semantic = SemanticSkillIndex(lambda: embedder, lambda: EVERYDAY, **kw)
    return env.matcher.semantic


def test_paraphrase_without_trigger_selects_skill(env: Env) -> None:
    _library(env)
    assert env.matcher.select("investigate battery developments and cite links") is None
    _attach(env, min_probability=0.5)
    sel = env.matcher.select("investigate battery developments and cite links")
    assert sel is not None and sel.skills == ("web-research",)
    assert "meaning match" in sel.reasons["web-research"]


def test_everyday_request_stays_on_normal_routing(env: Env) -> None:
    _library(env)
    _attach(env, min_probability=0.5)
    for query in ("open spotify please", "what's the weather today", "set a timer"):
        assert env.matcher.select(query) is None


def test_lexical_trigger_still_wins(env: Env) -> None:
    _library(env)
    _attach(env)
    sel = env.matcher.select("find sources on fusion")
    assert sel is not None and "trigger" in sel.reasons["web-research"]


def test_community_skills_never_trained_or_selected(env: Env) -> None:
    _library(env)
    idx = _attach(env, min_probability=0.0)
    eligible = [r.manifest for r in env.registry.catalog() if env.matcher._may_auto_activate(r)]
    probs = idx.probabilities("investigate developments and cite sources links", eligible)
    assert "community-skill" not in probs and NONE_CLASS in probs


def test_missing_embedder_falls_back_to_lexical(env: Env) -> None:
    _library(env)

    def broken() -> Any:
        raise FileNotFoundError("no model")

    env.matcher.semantic = SemanticSkillIndex(broken, lambda: EVERYDAY)
    assert env.matcher.select("investigate battery developments and cite links") is None
    sel = env.matcher.select("find sources on fusion")
    assert sel is not None


def test_retrains_when_skills_change(env: Env) -> None:
    _library(env)
    idx = _attach(env, min_probability=0.5)
    env.matcher.select("give me the short version of this report")
    first = idx._key
    env.registry.set_enabled("summarization", False)
    env.matcher.select("give me the short version of this report")
    assert idx._key != first
    assert "summarization" not in idx._classes
