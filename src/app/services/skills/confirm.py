"""
LLM confirmation for uncertain meaning-based skill matches.

The semantic classifier (semantic.py) runs a skill directly only when it is
confident. Below that, down to ``SKILLS_CONFIRM_MIN_PROBABILITY``, its top
skill is a *candidate*: one short, schema-constrained call to the configured
model (local by default) asks whether the request really needs that skill's
procedure. Anything other than an explicit ``true`` (error, timeout, refusal,
unparsable reply) means no: normal routing handles the request.

The request is fenced as ``<user_task>``; the skill's own text shown to the
model is limited to its name, description and examples (no instructions).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import TYPE_CHECKING, Any

from src.core.prompt_safety import neutralize, wrap_user_task


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from src.core.domain.skills import SkillManifest


logger = logging.getLogger(__name__)

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"use_skill": {"type": "boolean"}},
    "required": ["use_skill"],
}

_PROMPT = """You decide whether a request should be handled by a specialised multi-step \
procedure (a "skill") or answered or acted on directly.

Skill: {name}
What it does: {description}
Requests it is meant for, for example:
{examples}

Request:
{request}

Answer true only if the request needs this skill's procedure (for example \
researching with sources, analysing a document or data file, reviewing code, \
making a plan, judging evidence, debugging step by step).
Answer false if the request is a single direct action or lookup (open, search, \
read, show, list, add, remind, set, convert, a quick fact), small talk, or fits \
this skill only loosely.
Respond with JSON only: {{"use_skill": true}} or {{"use_skill": false}}"""


class SkillConfirmer:
    """Asks the LLM to confirm an uncertain skill match. Fails closed."""

    def __init__(
        self,
        llm_generate: Callable[..., Awaitable[str]] | None,
        timeout: float = 10.0,
    ) -> None:
        self.llm_generate = llm_generate
        self.timeout = timeout
        self.stats = {"asked": 0, "confirmed": 0, "failed": 0, "seconds": 0.0}

    def prompt(self, text: str, manifest: SkillManifest) -> str:
        examples = manifest.examples[:4] or manifest.triggers[:4]
        return _PROMPT.format(
            name=manifest.name,
            description=neutralize(manifest.description)[:400],
            examples="\n".join(f"- {neutralize(e)[:200]}" for e in examples) or "- (none)",
            request=wrap_user_task(text[:1500]),
        )

    async def confirm(self, text: str, manifest: SkillManifest) -> bool:
        if self.llm_generate is None:
            return False
        self.stats["asked"] += 1
        start = time.monotonic()
        try:
            raw = await asyncio.wait_for(
                self.llm_generate(
                    self.prompt(text, manifest),
                    structured=True,
                    json_schema=SCHEMA,
                    complexity="low",
                ),
                timeout=self.timeout,
            )
        except Exception as exc:  # timeout, provider error → no skill
            self.stats["failed"] += 1
            logger.info("skill confirmation failed (%s) — using normal routing", type(exc).__name__)
            return False
        finally:
            self.stats["seconds"] += time.monotonic() - start
        verdict = parse_verdict(str(raw or ""))
        if verdict:
            self.stats["confirmed"] += 1
        return verdict


def parse_verdict(raw: str) -> bool:
    """True only for an explicit ``{"use_skill": true}``."""
    text = raw.strip()
    fence = re.search(r"\{.*\}", text, re.DOTALL)
    if not fence:
        return False
    try:
        data = json.loads(fence.group(0))
    except ValueError:
        return False
    return isinstance(data, dict) and data.get("use_skill") is True
