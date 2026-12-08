"""
Skill Discovery — pick skills for a request without an LLM.

Two paths:

* **Explicit**: "use the code-review skill …", "with skills research and
  report-writing: …", or the ``/skill run`` command. Always honoured if the
  skill is runnable.
* **Automatic**: a skill is a candidate only when one of its ``triggers``
  phrases occurs in the request (a deliberate, reviewable activation
  condition). Candidates are then scored on IDF-weighted token overlap with
  the skill's name, keywords and description. Only candidates over
  ``min_score`` activate, at most ``max_skills`` of them.

Only metadata is used (name, description, triggers, keywords) — the instruction
bodies are never read for discovery (progressive disclosure). Matching costs a
few microseconds per skill and needs no embeddings, so it works on the 4 GB
floor tier and with no model loaded.

Community skills never auto-activate unless the operator opts in
(``allow_community_auto``): an over-broad trigger list is an easy way for a
malicious skill to insert itself into unrelated requests.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.core.domain.skills import SkillSelection, SkillSource


if TYPE_CHECKING:
    from src.app.services.skills.registry import SkillRegistry
    from src.app.services.skills.semantic import SemanticMatch, SemanticSkillIndex
    from src.core.domain.skills import SkillRecord


_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    [
        "a",
        "an",
        "the",
        "and",
        "or",
        "of",
        "to",
        "for",
        "in",
        "on",
        "at",
        "by",
        "with",
        "from",
        "into",
        "about",
        "this",
        "that",
        "these",
        "those",
        "it",
        "its",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "use",
        "used",
        "using",
        "when",
        "what",
        "which",
        "who",
        "how",
        "can",
        "could",
        "should",
        "would",
        "will",
        "please",
        "me",
        "my",
        "i",
        "you",
        "your",
        "we",
        "our",
        "us",
        "do",
        "does",
        "did",
        "any",
        "some",
        "all",
        "not",
        "no",
        "yes",
        "then",
        "than",
        "also",
        "via",
        "skill",
        "skills",
    ]
)
_EXPLICIT_RE = re.compile(
    r"\b(?:use|using|with|run|apply|activate)\s+(?:the\s+)?(?:skills?\s+)?"
    r"((?:[a-z0-9]+(?:-[a-z0-9]+)*)(?:\s*(?:,|and|\+)\s*[a-z0-9]+(?:-[a-z0-9]+)*)*)"
    r"\s+skills?\b",
    re.IGNORECASE,
)
_EXPLICIT_LIST_RE = re.compile(
    r"\b(?:with|using|use)\s+skills?\s*[:=]?\s*"
    r"([a-z0-9]+(?:-[a-z0-9]+)*(?:\s*(?:,|and|\+)\s*[a-z0-9]+(?:-[a-z0-9]+)*)*)",
    re.IGNORECASE,
)


def _stem(token: str) -> str:
    for suffix in ("ations", "ation", "ings", "ing", "ies", "es", "ed", "s"):
        if len(token) > len(suffix) + 3 and token.endswith(suffix):
            return token[: -len(suffix)] + ("y" if suffix == "ies" else "")
    return token


def tokenize(text: str) -> list[str]:
    return [_stem(t) for t in _TOKEN_RE.findall(text.lower()) if t not in _STOPWORDS]


def _normalise(text: str) -> str:
    return " ".join(_TOKEN_RE.findall(text.lower()))


@dataclass(frozen=True)
class SkillMatch:
    name: str
    score: float
    trigger: str | None


class SkillMatcher:
    def __init__(
        self,
        registry: SkillRegistry,
        *,
        min_score: float = 2.5,
        max_skills: int = 3,
        allow_community_auto: bool = False,
        semantic: SemanticSkillIndex | None = None,
    ) -> None:
        self.registry = registry
        # Optional meaning-based second stage (see semantic.py).
        self.semantic = semantic
        self.min_score = min_score
        self.max_skills = max_skills
        self.allow_community_auto = allow_community_auto
        self._index_key: tuple[tuple[str, str], ...] = ()
        self._idf: dict[str, float] = {}
        self._fields: dict[str, dict[str, Counter[str]]] = {}

    # ------------------------------------------------------------------
    def _ensure_index(self) -> list[SkillRecord]:
        records = self.registry.catalog()
        key = tuple((r.name, r.manifest.content_hash) for r in records)
        if key == self._index_key:
            return records
        docs: dict[str, dict[str, Counter[str]]] = {}
        df: Counter[str] = Counter()
        for record in records:
            m = record.manifest
            fields = {
                "name": Counter(tokenize(m.name.replace("-", " "))),
                "keywords": Counter(tokenize(" ".join(m.keywords))),
                "description": Counter(tokenize(m.description)),
                "triggers": Counter(tokenize(" ".join(m.triggers))),
            }
            docs[m.name] = fields
            vocab: set[str] = set()
            for counter in fields.values():
                vocab.update(counter)
            df.update(vocab)
        n = max(1, len(records))
        self._idf = {t: math.log(1 + n / c) for t, c in df.items()}
        self._fields = docs
        self._index_key = key
        return records

    # ------------------------------------------------------------------
    def explicit_names(self, text: str) -> list[str]:
        """Skill names the user asked for by name ("use the X skill")."""
        names: list[str] = []
        for regex in (_EXPLICIT_RE, _EXPLICIT_LIST_RE):
            for match in regex.finditer(text):
                for part in re.split(r"\s*(?:,|\band\b|\+)\s*", match.group(1)):
                    part = part.strip().lower()
                    if part and self.registry.get(part) is not None and part not in names:
                        names.append(part)
        return names

    def score(self, text: str) -> list[SkillMatch]:
        """All trigger-gated candidates with scores, best first."""
        records = self._ensure_index()
        normalised = f" {_normalise(text)} "
        query = Counter(tokenize(text))
        matches: list[SkillMatch] = []
        for record in records:
            m = record.manifest
            trigger = next((t for t in m.triggers if f" {_normalise(t)} " in normalised), None)
            if trigger is None:
                continue
            fields = self._fields.get(m.name, {})
            total = 2.0  # trigger hit
            weights = {"name": 1.5, "keywords": 1.0, "triggers": 0.5, "description": 0.4}
            for field_name, weight in weights.items():
                counter = fields.get(field_name, Counter())
                for token in query:
                    if token in counter:
                        total += weight * self._idf.get(token, 0.0)
            matches.append(SkillMatch(m.name, round(total, 3), trigger))
        matches.sort(key=lambda s: (-s.score, s.name))
        return matches

    def select(self, text: str) -> SkillSelection | None:
        """Pick skills for ``text`` or return None (normal Amadeus routing)."""
        explicit = self.explicit_names(text)
        if explicit:
            named = dict.fromkeys(explicit, "requested by name")
            return SkillSelection(tuple(explicit[: self.max_skills]), named, explicit=True)

        chosen: list[str] = []
        reasons: dict[str, str] = {}
        scores: dict[str, float] = {}
        for match in self.score(text):
            record = self.registry.get(match.name)
            if record is None or not self._may_auto_activate(record):
                continue
            if match.score < self.min_score:
                continue
            chosen.append(match.name)
            reasons[match.name] = f"trigger '{match.trigger}' (score {match.score:.2f})"
            scores[match.name] = match.score
            if len(chosen) >= self.max_skills:
                break
        if not chosen:
            return self._semantic_select(text)
        return SkillSelection(tuple(chosen), reasons, scores)

    def uncertain_candidate(self, text: str) -> SemanticMatch | None:
        """The meaning-based stage's unconfident top skill, if no rule matched.

        Only for requests that :meth:`select` turned down: no explicit name,
        no trigger. The caller decides (e.g. asks the LLM) whether to run it.
        """
        if self.semantic is None or self.explicit_names(text):
            return None
        if any(
            m.score >= self.min_score
            and (r := self.registry.get(m.name)) is not None
            and self._may_auto_activate(r)
            for m in self.score(text)
        ):
            return None
        eligible = [r.manifest for r in self.registry.catalog() if self._may_auto_activate(r)]
        return self.semantic.uncertain(text, eligible)

    def _may_auto_activate(self, record: SkillRecord) -> bool:
        if not record.manifest.auto_activate:
            return False
        return record.manifest.source is not SkillSource.COMMUNITY or self.allow_community_auto

    def _semantic_select(self, text: str) -> SkillSelection | None:
        if self.semantic is None:
            return None
        eligible = [r.manifest for r in self.registry.catalog() if self._may_auto_activate(r)]
        match = self.semantic.match(text, eligible)
        if match is None:
            return None
        reason = (
            f"meaning match p={match.probability:.2f} (next skill {match.runner_up:.2f}, "
            f"everyday request {match.none_probability:.2f})"
        )
        return SkillSelection((match.name,), {match.name: reason}, {match.name: match.probability})

    def search(self, text: str, limit: int = 8) -> list[tuple[SkillRecord, float]]:
        """Rank *all* known skills for a search query (no trigger gate)."""
        query = Counter(tokenize(text))
        results: list[tuple[SkillRecord, float]] = []
        for record in self.registry.list():
            m = record.manifest
            hay = Counter(
                tokenize(
                    " ".join((m.name.replace("-", " "), m.description, *m.keywords, *m.triggers))
                )
            )
            score = float(sum(1 for t in query if t in hay))
            if query and score:
                results.append((record, score))
        results.sort(key=lambda x: (-x[1], x[0].name))
        return results[:limit]
