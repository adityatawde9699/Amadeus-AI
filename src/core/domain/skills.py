"""
Domain model for Agent Skills.

A *skill* is a directory holding a ``SKILL.md`` in the agentskills.io format
(YAML frontmatter + Markdown instructions) plus an optional Amadeus sidecar,
``amadeus.yaml``, that declares what the skill needs from Amadeus: the
capabilities (permissions) it requests, the tools it may call, trigger phrases,
dependencies, and optionally a deterministic workflow.

Skills are data, never code: nothing in a skill directory is imported or
executed by loading it. Everything in this module is pure Python so it can be
used from ``core`` without pulling in infrastructure.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from pathlib import Path


# =============================================================================
# SOURCES AND TRUST
# =============================================================================


class SkillSource(StrEnum):
    """Where a skill came from. Determines precedence and default trust.

    Order (highest precedence first): built-in skills ship with Amadeus;
    vendored skills are third-party skills reviewed and pinned in this
    repository; organization skills come from operator-configured directories;
    user skills are written locally by the user; community skills were
    installed from a git repository at runtime.
    """

    BUILTIN = "builtin"
    VENDORED = "vendored"
    ORGANIZATION = "organization"
    USER = "user"
    COMMUNITY = "community"

    @property
    def precedence(self) -> int:
        """Lower wins a name collision."""
        return _PRECEDENCE[self]

    @property
    def reviewed_in_repo(self) -> bool:
        """True for skills whose content was reviewed as part of the codebase."""
        return self in (SkillSource.BUILTIN, SkillSource.VENDORED)

    @property
    def authored_by_amadeus(self) -> bool:
        """Instructions written by the Amadeus maintainers (highest prompt trust)."""
        return self is SkillSource.BUILTIN


_PRECEDENCE = {
    SkillSource.BUILTIN: 0,
    SkillSource.VENDORED: 1,
    SkillSource.ORGANIZATION: 2,
    SkillSource.USER: 3,
    SkillSource.COMMUNITY: 4,
}


class SkillMode(StrEnum):
    """How a skill executes.

    GUIDED   — the LLM follows the instructions inside the agent graph, limited
               to the skill's tools.
    WORKFLOW — a fixed sequence of tool calls declared in ``amadeus.yaml``; no
               LLM needed (works with no model loaded).
    """

    GUIDED = "guided"
    WORKFLOW = "workflow"


class SkillStage(StrEnum):
    """Coarse position in a multi-skill pipeline, used to order skills that do
    not declare explicit dependencies: gather → analyze → produce."""

    GATHER = "gather"
    ANALYZE = "analyze"
    PRODUCE = "produce"
    GENERAL = "general"

    @property
    def order(self) -> int:
        return {"gather": 0, "analyze": 1, "general": 2, "produce": 3}[self.value]


# =============================================================================
# CAPABILITIES (the permission vocabulary skills request)
# =============================================================================


@dataclass(frozen=True)
class CapabilitySpec:
    name: str
    description: str
    sensitive: bool


# Sensitive capabilities are never granted implicitly: the user must grant
# each one explicitly (``/skill grant <skill> <capability>``), whatever the
# skill's source. The tool-level gates (permission profile, confirmation,
# taint gate) still apply on top of a grant.
CAPABILITIES: dict[str, CapabilitySpec] = {
    spec.name: spec
    for spec in (
        CapabilitySpec("web.search", "Search the web, news, weather and market data", False),
        CapabilitySpec("web.fetch", "Download and read web pages", False),
        CapabilitySpec("filesystem.read", "Read and search files in the agent workspace", False),
        CapabilitySpec("filesystem.write", "Create, copy, move and write files", True),
        CapabilitySpec("filesystem.delete", "Delete files", True),
        CapabilitySpec("code.execute", "Run Python code in the sandbox", True),
        CapabilitySpec("shell.execute", "Run shell commands on the host", True),
        CapabilitySpec("system.monitor", "Read system health (CPU, memory, disk, network)", False),
        CapabilitySpec("system.control", "Open/close applications and control the OS", True),
        CapabilitySpec("tasks.read", "Read tasks, notes, reminders and timers", False),
        CapabilitySpec(
            "tasks.write", "Create and update tasks, notes, reminders and timers", False
        ),
        CapabilitySpec("memory.read", "Read long-term goals and memories", False),
        CapabilitySpec("memory.write", "Store or forget long-term memories and goals", False),
        CapabilitySpec("schedule.write", "Schedule background agent runs and execute goals", True),
        CapabilitySpec("email.read", "Read the user's email", True),
        CapabilitySpec("email.send", "Send email on the user's behalf", True),
        CapabilitySpec("compute.math", "Calculations and unit conversions", False),
        CapabilitySpec("time.read", "Read the date and time", False),
        CapabilitySpec("plugins.manage", "Install or change Amadeus plugins", True),
        CapabilitySpec("external.call", "Call third-party MCP / unknown tools", True),
    )
}


def is_sensitive(capability: str) -> bool:
    """Unknown capabilities are treated as sensitive (fail closed)."""
    spec = CAPABILITIES.get(capability)
    return True if spec is None else spec.sensitive


# =============================================================================
# MANIFEST
# =============================================================================


@dataclass(frozen=True)
class WorkflowStep:
    """One deterministic step: call ``tool`` with ``args`` (templated), or run
    ``script`` (a file in the skill's ``scripts/``) through the sandboxed
    ``execute_python_script`` tool."""

    id: str
    tool: str | None = None
    args: dict[str, str] = field(default_factory=dict)
    script: str | None = None
    optional: bool = False


@dataclass(frozen=True)
class OutputValidation:
    """Checks applied to a skill's final output."""

    min_chars: int = 1
    max_chars: int | None = None
    must_include: tuple[str, ...] = ()
    must_not_include: tuple[str, ...] = ()


@dataclass(frozen=True)
class SkillManifest:
    """Everything Amadeus knows about a skill without reading its body.

    Built from ``SKILL.md`` frontmatter + ``amadeus.yaml``. The instruction body
    itself is loaded lazily by the skill loader (progressive disclosure).
    """

    name: str
    description: str
    path: Path
    source: SkillSource
    # --- agentskills.io frontmatter ---
    license: str | None = None
    compatibility: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)
    allowed_tools: tuple[str, ...] = ()  # informational only, never a grant
    # --- amadeus.yaml ---
    version: str = "0.0.0"
    requires_amadeus: str | None = None  # e.g. ">=6.0"
    triggers: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()  # requested permissions
    tools: tuple[str, ...] = ()  # Amadeus tools the skill may call
    depends: tuple[str, ...] = ()
    stage: SkillStage = SkillStage.GENERAL
    mode: SkillMode = SkillMode.GUIDED
    expert: str = "generalist"
    max_iterations: int = 4
    workflow: tuple[WorkflowStep, ...] = ()
    output_template: str | None = None
    validation: OutputValidation = field(default_factory=OutputValidation)
    prompt_sections: tuple[str, ...] = ()
    auto_activate: bool = True
    # Guided steps: must the model call a tool before answering? (web
    # research, code review: yes; planning advice: no)
    require_tools: bool = False
    # Example requests (natural phrasings) for meaning-based matching.
    examples: tuple[str, ...] = ()
    has_sidecar: bool = False
    # --- integrity / provenance ---
    content_hash: str = ""
    body_chars: int = 0

    def catalog_line(self) -> str:
        """The ~100-token summary used for discovery (never the body)."""
        desc = self.description.strip().replace("\n", " ")
        if len(desc) > 200:
            desc = desc[:197].rstrip() + "..."
        return f"- {self.name}: {desc}"


# =============================================================================
# RUNTIME RECORDS
# =============================================================================


class SkillStatus(StrEnum):
    READY = "ready"  # enabled, valid, required tools present, permissions granted
    NEEDS_PERMISSION = "needs_permission"  # enabled but a requested capability is not granted
    DISABLED = "disabled"  # turned off by the user
    NEEDS_REVIEW = "needs_review"  # never approved (user/org skills on first discovery)
    UNAVAILABLE = "unavailable"  # required tools missing / incompatible version
    BLOCKED = "blocked"  # integrity failure or dangerous scan verdict
    INVALID = "invalid"  # malformed; never loaded


@dataclass(frozen=True)
class SkillRecord:
    """A manifest plus its live state in this installation."""

    manifest: SkillManifest
    status: SkillStatus
    enabled: bool
    granted: frozenset[str]
    problems: tuple[str, ...] = ()
    scan_verdict: str | None = None
    origin: dict[str, str] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.manifest.name

    @property
    def missing_grants(self) -> tuple[str, ...]:
        return tuple(c for c in self.manifest.capabilities if c not in self.granted)

    @property
    def runnable(self) -> bool:
        return self.status in (SkillStatus.READY, SkillStatus.NEEDS_PERMISSION)


@dataclass(frozen=True)
class SkillSelection:
    """Which skills were chosen for a request, and why."""

    skills: tuple[str, ...]
    reasons: dict[str, str]
    scores: dict[str, float] = field(default_factory=dict)
    explicit: bool = False
