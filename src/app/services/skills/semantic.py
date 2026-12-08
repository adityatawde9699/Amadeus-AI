"""
Meaning-based skill matching: a second stage after the lexical matcher.

The lexical matcher only auto-activates on a trigger phrase, which is precise
but misses paraphrases ("dig into X and back it up with links"). This stage
embeds the request with the same local MiniLM model the IntentRouter uses
and runs a small classifier over it:

* one class per auto-activatable skill, trained on the skill's description,
  triggers and ``examples`` (from ``amadeus.yaml``);
* a ``none`` class trained on *everyday one-tool requests*, the IntentRouter's
  training phrases ("open spotify", "search the web for X", "what's the
  weather"), so ordinary commands stay on the normal routing path.

Training is the IntentRouter's class-balanced softmax (numpy, deterministic,
well under a second) and is redone when the eligible skill set changes.

A skill is chosen only if its probability is at least ``min_probability``,
beats the runner-up skill by ``margin`` and beats ``none`` (fail closed:
otherwise normal routing handles the request). Only one skill is chosen this
way; composing several still needs triggers or names. No embedder (or any
error) means no semantic stage.

History: a nearest-neighbour version with cosine thresholds was tried first.
It tuned to 18/19 on the tuning set but scored 0% recall on held-out
phrasings (absolute cosine scores did not transfer), so it was replaced.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from src.core.domain.skills import SkillManifest


logger = logging.getLogger(__name__)

NONE_CLASS = "__none__"
# Tuned on evals/datasets/skills_selection.yaml, the burned held-out set #1
# and the routing negatives; reported on held-out set #2.
DEFAULT_MIN_PROBABILITY = 0.70
DEFAULT_MARGIN = 0.0


@dataclass(frozen=True)
class SemanticMatch:
    name: str
    probability: float
    runner_up: float
    none_probability: float


def _prototypes(manifest: SkillManifest) -> list[str]:
    first_sentence = manifest.description.split(". ")[0].strip()
    protos = [first_sentence, *manifest.triggers, *manifest.examples]
    return [p for p in dict.fromkeys(protos) if p]


class SemanticSkillIndex:
    """Skill-vs-everyday-request classifier over sentence embeddings."""

    def __init__(
        self,
        embedder_provider: Callable[[], Any],
        background_provider: Callable[[], Iterable[str]] | None = None,
        min_probability: float = DEFAULT_MIN_PROBABILITY,
        margin: float = DEFAULT_MARGIN,
    ) -> None:
        self._embedder_provider = embedder_provider
        self._background_provider = background_provider
        self.min_probability = min_probability
        self.margin = margin
        self._lock = threading.Lock()
        self._key = ""
        self._classes: list[str] = []
        self._w: Any = None
        self._b: Any = None
        self._background: Any = None
        self._failed = False

    # ------------------------------------------------------------------
    def _embedder(self) -> Any:
        if self._failed:
            return None
        try:
            return self._embedder_provider()
        except Exception as exc:  # embedder missing → lexical only
            logger.warning("Semantic skill matching disabled: %s", exc)
            self._failed = True
            return None

    def _encode(self, texts: list[str]) -> Any:
        embedder = self._embedder()
        if embedder is None:
            return None
        return embedder.encode(texts, normalize_embeddings=True, show_progress_bar=False)

    def _background_vectors(self) -> Any:
        if self._background is None:
            phrases: list[str] = []
            if self._background_provider is not None:
                phrases = list(dict.fromkeys(p for p in self._background_provider() if p))
            vectors = self._encode(phrases) if phrases else None
            self._background = vectors if vectors is not None else False
        return self._background if self._background is not False else None

    def _train(self, manifests: list[SkillManifest]) -> bool:
        import numpy as np

        from src.app.services.intent_router import train_softmax

        protos = {m.name: _prototypes(m) for m in manifests}
        key = hashlib.sha256(
            repr(sorted((n, tuple(p)) for n, p in protos.items())).encode()
        ).hexdigest()
        if key == self._key and self._w is not None:
            return True
        texts = [p for name in sorted(protos) for p in protos[name]]
        labels = [name for name in sorted(protos) for _ in protos[name]]
        background = self._background_vectors()
        skill_x = self._encode(texts) if texts else None
        if skill_x is None or background is None:
            return False
        x = np.vstack([skill_x, background])
        y = labels + [NONE_CLASS] * len(background)
        self._classes, self._w, self._b = train_softmax(x, y)
        self._key = key
        logger.info(
            "Semantic skill classifier trained: %d skills, %d skill phrases, %d everyday phrases",
            len(protos),
            len(texts),
            len(background),
        )
        return True

    # ------------------------------------------------------------------
    def probabilities(self, text: str, manifests: list[SkillManifest]) -> dict[str, float]:
        """Class probabilities (skills + ``__none__``); empty when unavailable."""
        if not manifests:
            return {}
        import numpy as np

        with self._lock:
            if not self._train(manifests):
                return {}
            query = self._encode([text])
            if query is None:
                return {}
            logits = self._w @ query[0] + self._b
        z = np.exp(logits - logits.max())
        probs = z / z.sum()
        return {c: float(p) for c, p in zip(self._classes, probs, strict=True)}

    def match(self, text: str, manifests: list[SkillManifest]) -> SemanticMatch | None:
        try:
            probs = self.probabilities(text, manifests)
        except Exception:  # never break request handling
            logger.debug("semantic skill scoring failed", exc_info=True)
            return None
        skills = sorted(
            ((c, p) for c, p in probs.items() if c != NONE_CLASS),
            key=lambda item: item[1],
            reverse=True,
        )
        if not skills:
            return None
        name, best = skills[0]
        runner_up = skills[1][1] if len(skills) > 1 else 0.0
        none_p = probs.get(NONE_CLASS, 0.0)
        if best >= self.min_probability and best - runner_up >= self.margin and best > none_p:
            return SemanticMatch(name, best, runner_up, none_p)
        return None


def routing_background_phrases() -> list[str]:
    """Everyday one-tool requests: the IntentRouter's training phrases."""
    from src.app.services.routing_data import GLOBAL_INTENTS, TOOL_EXAMPLES, TRAINING_DATA

    tables = (TRAINING_DATA, GLOBAL_INTENTS, TOOL_EXAMPLES)
    return [p for table in tables for phrases in table.values() for p in phrases]
