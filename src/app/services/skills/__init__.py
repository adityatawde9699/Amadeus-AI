"""
Agent Skills for Amadeus.

Modules:

* ``registry``      — discovery across skill roots, lifecycle, dependency order
* ``discovery``     — LLM-free selection (explicit names, trigger-gated scoring)
* ``loader``        — progressive, budgeted instruction loading + references
* ``permissions``   — capability ↔ tool mapping over the existing ToolRegistry
* ``runtime``       — execution (workflow / guided-in-graph), composition, validation
* ``observability`` — run records, metrics, persistence
* ``commands``      — the ``/skill`` command service (all state changes go here)

``build_skill_engine`` wires them from Settings; see
docs/architecture/skill_architecture.md.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.app.services.skills.commands import CommandReply, SkillCommandService
from src.app.services.skills.discovery import SkillMatcher
from src.app.services.skills.loader import SkillLoader
from src.app.services.skills.observability import SkillExecutionRecorder
from src.app.services.skills.registry import SkillRegistry, SkillRoot
from src.app.services.skills.runtime import SkillOutcome, SkillRuntime
from src.core.domain.models import PermissionProfile
from src.core.domain.skills import SkillSource
from src.infra.skills.installer import SkillInstaller
from src.infra.skills.state_store import SkillStateStore


if TYPE_CHECKING:
    from collections.abc import Callable

    from src.app.services.agent_loop import AmadeusGraph
    from src.app.services.tool_registry import ToolRegistry
    from src.core.config import Settings
    from src.infra.tools.base import ToolExecutor


__all__ = [
    "CommandReply",
    "SkillCommandService",
    "SkillEngine",
    "SkillOutcome",
    "SkillRegistry",
    "SkillRuntime",
    "build_skill_engine",
    "skill_roots",
]

logger = logging.getLogger(__name__)


@dataclass
class SkillEngine:
    registry: SkillRegistry
    matcher: SkillMatcher
    loader: SkillLoader
    recorder: SkillExecutionRecorder
    runtime: SkillRuntime
    commands: SkillCommandService


def _amadeus_version() -> str:
    try:
        return metadata.version("amadeus-ai")
    except metadata.PackageNotFoundError:
        return "6.0.0"


def skill_roots(settings: Settings) -> list[SkillRoot]:
    base = settings.BASE_DIR / "skills"
    data = settings.skills_data_dir
    roots = [
        SkillRoot(base / "core", SkillSource.BUILTIN),
        SkillRoot(base / "vendor", SkillSource.VENDORED),
    ]
    roots.extend(
        SkillRoot(Path(d).expanduser(), SkillSource.ORGANIZATION) for d in settings.SKILLS_ORG_DIRS
    )
    roots.append(SkillRoot(data / "custom", SkillSource.USER))
    roots.append(SkillRoot(data / "installed", SkillSource.COMMUNITY))
    return roots


def build_skill_engine(
    settings: Settings,
    tool_registry: ToolRegistry,
    *,
    graph: AmadeusGraph | None,
    tool_executor: ToolExecutor,
    embedder_provider: Callable[[], Any] | None = None,
) -> SkillEngine:
    data_dir = settings.skills_data_dir
    (data_dir / "custom").mkdir(parents=True, exist_ok=True)
    state = SkillStateStore(data_dir / "skills.lock.json")
    registry = SkillRegistry(
        skill_roots(settings), state, tool_registry, amadeus_version=_amadeus_version()
    )
    registry.refresh()
    matcher = SkillMatcher(
        registry,
        min_score=settings.SKILLS_MIN_SCORE,
        max_skills=settings.SKILLS_MAX_PER_TASK,
        allow_community_auto=settings.SKILLS_AUTO_ACTIVATE_COMMUNITY,
    )
    if settings.SKILLS_SEMANTIC_MATCHING and embedder_provider is not None:
        from src.app.services.skills.semantic import (
            SemanticSkillIndex,
            routing_background_phrases,
        )

        matcher.semantic = SemanticSkillIndex(
            embedder_provider,
            routing_background_phrases,
            min_probability=settings.SKILLS_SEMANTIC_MIN_PROBABILITY,
        )
    loader = SkillLoader(default_budget=settings.SKILLS_INSTRUCTION_BUDGET_CHARS)
    recorder = SkillExecutionRecorder()
    runtime = SkillRuntime(
        registry,
        matcher,
        loader,
        recorder,
        graph=graph,
        tool_executor=tool_executor,
        auto_activate=settings.SKILLS_AUTO_ACTIVATE,
        instruction_budget=settings.SKILLS_INSTRUCTION_BUDGET_CHARS,
    )
    if (
        matcher.semantic is not None
        and settings.SKILLS_LLM_CONFIRM
        and graph is not None
        and graph.llm_generate is not None
    ):
        from src.app.services.skills.confirm import SkillConfirmer

        matcher.semantic.confirm_min_probability = settings.SKILLS_CONFIRM_MIN_PROBABILITY
        runtime.confirmer = SkillConfirmer(graph.llm_generate)
    installer = (
        SkillInstaller(
            data_dir,
            allowed_hosts=tuple(settings.SKILLS_ALLOWED_HOSTS),
            trusted_repos=tuple(settings.SKILLS_TRUSTED_REPOS),
        )
        if settings.SKILLS_ALLOW_INSTALL
        else None
    )
    try:
        grant_profile = PermissionProfile(settings.SKILLS_SENSITIVE_GRANT_PROFILE)
    except ValueError:
        grant_profile = PermissionProfile.SYSTEM_FULL
    commands = SkillCommandService(
        registry,
        matcher,
        runtime,
        installer,
        recorder,
        catalog_path=settings.BASE_DIR / "skills" / "catalog.yaml",
        sensitive_grant_profile=grant_profile,
    )
    return SkillEngine(registry, matcher, loader, recorder, runtime, commands)
