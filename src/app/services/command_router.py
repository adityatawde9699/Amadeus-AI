"""
CommandRouter — explicit command-and-control entry point (v5).

In conversation-only mode, certain inputs are *commands*, not chat: they kick
off a task whose output is persisted to AMASPACE while the channel receives
only status notifications. The canonical example is::

    Research <topic>

This router recognises such commands, executes them via the appropriate
application service (the Research Engine), and drives a notification callback
through the task lifecycle (started → [progress] → completed / failed).

It is transport-agnostic: the caller supplies a ``notify`` coroutine, so the
same router works for Telegram, CLI, or any future channel.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from src.core.domain.notifications import NotificationKind, TaskNotification


if TYPE_CHECKING:
    from src.core.domain.context import RequestContext
    from src.research.orchestrator import ResearchOrchestrator


logger = logging.getLogger(__name__)

NotifyCallback = Callable[[TaskNotification], Awaitable[None]]

# Leading verbs that introduce a research command.
_RESEARCH_PREFIXES = ("research ", "/research ", "deep research ", "deep-research ")
# Skill management commands ("/skill list", "/skills").
_SKILL_COMMANDS = ("/skill", "/skills")

ReplyCallback = Callable[[str, list[list[tuple[str, str]]]], Awaitable[None]]


@dataclass(frozen=True)
class ParsedCommand:
    name: str
    argument: str


class CommandRouter:
    def __init__(
        self,
        research_orchestrator: ResearchOrchestrator | None = None,
        *,
        forward_progress: bool = False,
        skill_commands: Callable[[], Any] | None = None,
    ) -> None:
        self._research = research_orchestrator
        self._forward_progress = forward_progress
        # Zero-arg provider returning a SkillCommandService (or None).
        self._skill_commands = skill_commands

    # ------------------------------------------------------------------
    def parse(self, text: str) -> ParsedCommand | None:
        """Return a ParsedCommand if *text* is a recognised command, else None."""
        stripped = text.strip()
        lowered = stripped.lower()
        head, _, rest = stripped.partition(" ")
        # "/skill@MyBot list" — Telegram appends the bot name in group chats.
        if head.lower().split("@", 1)[0] in _SKILL_COMMANDS:
            return ParsedCommand(name="skill", argument=rest.strip())
        for prefix in _RESEARCH_PREFIXES:
            if lowered.startswith(prefix):
                topic = stripped[len(prefix) :].strip()
                if topic:
                    return ParsedCommand(name="research", argument=topic)
        return None

    async def try_handle(
        self,
        text: str,
        *,
        notify: NotifyCallback,
        request_id: str | None = None,
        session_id: str | None = None,
        context: RequestContext | None = None,
        reply: ReplyCallback | None = None,
    ) -> bool:
        """Execute *text* as a command if recognised.

        Returns True when the input was handled as a command (so the caller
        should NOT fall through to the conversational pipeline), False otherwise.

        ``context`` (the caller's RequestContext) is required for skill
        commands, which act with the caller's permission profile. ``reply``
        sends text with optional buttons; without it, replies go through
        ``notify`` as INFO notifications.
        """
        parsed = self.parse(text)
        if parsed is None:
            return False

        if parsed.name == "skill":
            await self._handle_skill(parsed.argument, notify, context, reply)
            return True

        if parsed.name == "research":
            # Bare-word "research …" (no slash) yields to a matching skill, so
            # "research X and prepare a report" reaches the skill pipeline.
            # "/research" is an explicit command and always runs.
            if not text.lstrip().startswith("/") and self._skill_would_handle(text):
                return False
            await self._handle_research(parsed.argument, notify, request_id, session_id)
            return True

        return False

    def _skill_would_handle(self, text: str) -> bool:
        service = self._skill_commands() if self._skill_commands else None
        runtime = getattr(service, "runtime", None)
        if runtime is None:
            return False
        try:
            return runtime.select(text) is not None
        except Exception:  # never break the command path
            logger.debug("skill selection failed in command router", exc_info=True)
            return False

    # ------------------------------------------------------------------
    async def _handle_skill(
        self,
        argument: str,
        notify: NotifyCallback,
        context: RequestContext | None,
        reply: ReplyCallback | None,
    ) -> None:
        service = self._skill_commands() if self._skill_commands is not None else None
        if service is None or context is None:
            await notify(TaskNotification.failed("Skills", "Skills are not available."))
            return
        result = await service.handle(argument, context)
        if reply is not None:
            await reply(result.text, result.buttons)
        else:
            await notify(TaskNotification(NotificationKind.INFO, "Skills", result.text))

    async def handle_skill_action(
        self,
        token: str,
        *,
        context: RequestContext,
        notify: NotifyCallback,
        reply: ReplyCallback | None = None,
    ) -> bool:
        """Run the command behind a skill button token (same session only)."""
        service = self._skill_commands() if self._skill_commands is not None else None
        if service is None:
            return False
        command = service.resolve_action(token, context.session_id)
        if command is None:
            return False
        await self._handle_skill(command, notify, context, reply)
        return True

    # ------------------------------------------------------------------
    async def _handle_research(
        self,
        topic: str,
        notify: NotifyCallback,
        request_id: str | None,
        session_id: str | None,
    ) -> None:
        title = "Research"
        if self._research is None:
            await notify(TaskNotification.failed(title, "Research engine is not available."))
            return

        await notify(TaskNotification.started(title, detail=f"Topic: {topic}"))

        async def _progress(msg: str) -> None:
            if self._forward_progress:
                await notify(TaskNotification.progress(title, msg))
            else:
                logger.info("research_progress: %s", msg)

        try:
            result = await self._research.run(
                topic,
                request_id=request_id,
                session_id=session_id,
                progress=_progress,
            )
        except Exception as exc:
            logger.exception("research command failed for topic=%r", topic)
            await notify(TaskNotification.failed(title, f"Research failed: {type(exc).__name__}."))
            return

        detail = (
            f"Topic: {topic} — {result.manifest.source_count} source(s), "
            f"{result.manifest.question_count} question(s)."
        )
        await notify(
            TaskNotification.completed(title, artifacts=tuple(result.artifacts), detail=detail)
        )
