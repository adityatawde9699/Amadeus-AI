"""Shared fixtures for the Agent Skills tests.

Everything is isolated: skill roots and the lock file live in ``tmp_path``,
tools are fakes that record their calls, and the LLM is a scripted function.
No network, no model, no real filesystem side effects outside ``tmp_path``.
"""

from __future__ import annotations

import json
import textwrap
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from src.app.services.agent_loop import AmadeusGraph
from src.app.services.skills.commands import SkillCommandService
from src.app.services.skills.discovery import SkillMatcher
from src.app.services.skills.loader import SkillLoader
from src.app.services.skills.observability import SkillExecutionRecorder
from src.app.services.skills.registry import SkillRegistry, SkillRoot
from src.app.services.skills.runtime import SkillRuntime
from src.app.services.tool_registry import ToolRegistry
from src.core.domain.context import RequestContext
from src.core.domain.models import PermissionProfile
from src.core.domain.skills import SkillSource
from src.infra.skills.state_store import SkillStateStore
from src.infra.tools.base import Tool, ToolCapability, ToolCategory, ToolExecutor


if TYPE_CHECKING:
    import re
    from collections.abc import Callable
    from pathlib import Path


# ---------------------------------------------------------------------------
# Skill directory builder
# ---------------------------------------------------------------------------


def write_skill(
    root: Path,
    name: str,
    description: str = "A test skill. Use when testing.",
    body: str = "# Instructions\n\nDo the thing carefully.",
    sidecar: dict[str, Any] | None = None,
    frontmatter_extra: str = "",
    files: dict[str, str] | None = None,
) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    fm = f"---\nname: {name}\ndescription: {json.dumps(description)}\n{frontmatter_extra}---\n"
    (skill_dir / "SKILL.md").write_text(fm + textwrap.dedent(body), encoding="utf-8")
    if sidecar is not None:
        (skill_dir / "amadeus.yaml").write_text(yaml.safe_dump(sidecar), encoding="utf-8")
    for rel, content in (files or {}).items():
        path = skill_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return skill_dir


# ---------------------------------------------------------------------------
# Fake tools
# ---------------------------------------------------------------------------


@dataclass
class ToolCalls:
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def names(self) -> list[str]:
        return [n for n, _ in self.calls]


def build_tools(calls: ToolCalls) -> ToolRegistry:
    registry = ToolRegistry()

    def make(name: str, result: str | Callable[..., str]) -> Callable[..., Any]:
        async def fn(**kwargs: Any) -> str:
            calls.calls.append((name, kwargs))
            return result(**kwargs) if callable(result) else result

        return fn

    def add(
        name: str,
        category: ToolCategory,
        params: list[str],
        result: str | Callable[..., str],
        **cap: Any,
    ) -> None:
        # Build a function with an explicit signature so ToolExecutor's
        # argument validation works as it does for real tools.
        ns: dict[str, Any] = {"_impl": make(name, result)}
        args = ", ".join(f"{p}: str = ''" for p in params)
        call = ", ".join(f"{p}={p}" for p in params)
        exec(  # noqa: S102 — test helper building a fixed-signature wrapper
            f"async def {name}({args}):\n    return await _impl({call})", ns
        )
        registry.register(
            Tool(
                name=name,
                function=ns[name],
                description=f"{name} tool",
                category=category,
                requires_confirmation=cap.get("requires_confirmation", False),
                capability=ToolCapability(name=name, **cap),
            )
        )

    add(
        "web_search",
        ToolCategory.WEB_RESEARCH,
        ["query"],
        lambda query="": f"Results for {query}: https://example.org/a — finding A",
    )
    add(
        "fetch_webpage_content",
        ToolCategory.WEB_RESEARCH,
        ["url"],
        lambda url="": f"Page {url}: detailed content",
    )
    add(
        "fs_read_file",
        ToolCategory.FILE_SYSTEM,
        ["path"],
        lambda path="": f"contents of {path}",
        min_permission="standard",
    )
    add(
        "fs_write_file",
        ToolCategory.FILE_SYSTEM,
        ["path", "content"],
        "written",
        requires_confirmation=True,
        min_permission="system_full",
        modifies_filesystem=True,
    )
    add(
        "terminal_cmd",
        ToolCategory.DEVELOPER,
        ["command"],
        "ran",
        requires_confirmation=True,
        risk_level="critical",
        min_permission="system_full",
    )
    add("get_full_system_report", ToolCategory.MONITORING, [], "CPU 12%, RAM 40%")
    add("check_system_alerts", ToolCategory.MONITORING, [], "No alerts")
    add(
        "get_disk_usage",
        ToolCategory.MONITORING,
        ["path"],
        lambda path="": f"Disk {path}: 50% used",
    )
    add(
        "send_email",
        ToolCategory.COMMUNICATION,
        ["to", "subject", "body"],
        "sent",
        requires_confirmation=True,
        min_permission="standard",
    )
    add("list_tasks", ToolCategory.TASK_MANAGER, [], "No tasks", min_permission="read_only")
    add(
        "add_task",
        ToolCategory.TASK_MANAGER,
        ["task_content"],
        lambda task_content="": f"Task added: {task_content}",
        min_permission="standard",
    )
    return registry


# ---------------------------------------------------------------------------
# Scripted LLM
# ---------------------------------------------------------------------------


class ScriptedLLM:
    """Returns queued responses; ``rules`` map a regex on the prompt to a reply."""

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.queue: list[str] = []
        self.rules: list[tuple[re.Pattern[str], str]] = []

    def finish(self, answer: str) -> str:
        return json.dumps(
            {"plan": "p", "intent": "i", "tool": "FINISH", "args": {"answer": answer}}
        )

    def call(self, tool: str, **args: Any) -> str:
        return json.dumps({"plan": "p", "intent": "i", "tool": tool, "args": args})

    async def __call__(self, prompt: str, **_: Any) -> str:
        self.prompts.append(prompt)
        for pattern, reply in self.rules:
            if pattern.search(prompt):
                return reply
        if self.queue:
            return self.queue.pop(0)
        return self.finish("default answer from the scripted model, long enough to pass")


# ---------------------------------------------------------------------------
# Engine fixture
# ---------------------------------------------------------------------------


@dataclass
class Env:
    root: Path
    core: Path
    vendor: Path
    custom: Path
    installed: Path
    state: SkillStateStore
    tools: ToolRegistry
    calls: ToolCalls
    llm: ScriptedLLM
    graph: AmadeusGraph
    executor: ToolExecutor
    registry: SkillRegistry
    matcher: SkillMatcher
    loader: SkillLoader
    recorder: SkillExecutionRecorder
    runtime: SkillRuntime
    commands: SkillCommandService

    def refresh(self) -> None:
        self.registry.refresh()


def make_context(
    profile: PermissionProfile = PermissionProfile.STANDARD, session: str = "chat-1"
) -> RequestContext:
    return RequestContext(
        request_id=str(uuid.uuid4()), session_id=session, user_id=session, permissions=profile
    )


@pytest.fixture
def ctx() -> RequestContext:
    return make_context()


@pytest.fixture
def env(tmp_path: Path) -> Env:
    roots = {k: tmp_path / k for k in ("core", "vendor", "custom", "installed")}
    for path in roots.values():
        path.mkdir()
    calls = ToolCalls()
    tools = build_tools(calls)
    state = SkillStateStore(tmp_path / "skills.lock.json")
    registry = SkillRegistry(
        [
            SkillRoot(roots["core"], SkillSource.BUILTIN),
            SkillRoot(roots["vendor"], SkillSource.VENDORED),
            SkillRoot(roots["custom"], SkillSource.USER),
            SkillRoot(roots["installed"], SkillSource.COMMUNITY),
        ],
        state,
        tools,
        amadeus_version="6.0.0",
    )
    llm = ScriptedLLM()
    executor = ToolExecutor(max_retries=0)
    graph = AmadeusGraph(tool_registry=tools, tool_executor=executor, llm_generate=llm)
    matcher = SkillMatcher(registry, min_score=2.5, max_skills=3)
    loader = SkillLoader(default_budget=2400)
    recorder = SkillExecutionRecorder(persist=False)
    runtime = SkillRuntime(registry, matcher, loader, recorder, graph=graph, tool_executor=executor)
    commands = SkillCommandService(registry, matcher, runtime, None, recorder)
    return Env(
        tmp_path,
        roots["core"],
        roots["vendor"],
        roots["custom"],
        roots["installed"],
        state,
        tools,
        calls,
        llm,
        graph,
        executor,
        registry,
        matcher,
        loader,
        recorder,
        runtime,
        commands,
    )
