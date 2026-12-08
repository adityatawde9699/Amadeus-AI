"""
Capability ↔ tool mapping and the effective-tool computation for skills.

This is a *view* over the existing :class:`ToolRegistry`; it registers nothing.
A skill may call a tool only when every one of these holds:

1. the tool is listed in the skill's ``amadeus.yaml`` ``tools``;
2. the tool is registered in this installation;
3. the capability the tool maps to was granted to the skill by the user.

Then, at call time and unchanged, the ToolExecutor applies the session's
permission profile, the tool's confirmation requirement and the taint gate.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.core.domain.skills import CAPABILITIES, SkillManifest
from src.infra.tools.base import ToolCategory


if TYPE_CHECKING:
    from src.app.services.tool_registry import ToolRegistry
    from src.infra.tools.base import Tool


# Explicit mapping for tools whose category alone is ambiguous.
TOOL_CAPABILITIES: dict[str, str] = {
    # web
    "web_search": "web.search",
    "wikipedia_search": "web.search",
    "get_news": "web.search",
    "get_weather": "web.search",
    "get_stock_price": "web.search",
    "get_crypto_price": "web.search",
    "convert_currency": "web.search",
    "fetch_webpage_content": "web.fetch",
    "open_website": "system.control",  # opens a browser on the host
    # filesystem
    "fs_read_file": "filesystem.read",
    "fs_list_directory": "filesystem.read",
    "fs_search_files": "filesystem.read",
    "search_file": "filesystem.read",
    "search_codebase": "filesystem.read",
    "search_workspace": "filesystem.read",
    "fs_write_file": "filesystem.write",
    "create_folder": "filesystem.write",
    "copy_file": "filesystem.write",
    "move_file": "filesystem.write",
    "delete_file": "filesystem.delete",
    # developer
    "execute_python_script": "code.execute",
    "terminal_cmd": "shell.execute",
    "manage_plugins": "plugins.manage",
    # tasks
    "list_tasks": "tasks.read",
    "get_task_summary": "tasks.read",
    "list_notes": "tasks.read",
    "get_note": "tasks.read",
    "list_reminders": "tasks.read",
    "pomodoro_status": "tasks.read",
    "add_task": "tasks.write",
    "complete_task": "tasks.write",
    "create_note": "tasks.write",
    "add_reminder": "tasks.write",
    "set_timer": "tasks.write",
    "start_pomodoro": "tasks.write",
    "stop_pomodoro": "tasks.write",
    # memory / goals
    "list_active_goals": "memory.read",
    "store_core_memory": "memory.write",
    "forget_core_memory": "memory.write",
    "create_goal": "memory.write",
    "update_goal": "memory.write",
    "decompose_goal": "memory.write",
    "schedule_future_task": "schedule.write",
    "execute_goal": "schedule.write",
    # email
    "read_unread_emails": "email.read",
    "read_outlook_emails": "email.read",
    "send_email": "email.send",
    "send_outlook_email": "email.send",
    # office documents (Windows-only tools)
    "read_excel_spreadsheet": "filesystem.read",
    "create_excel_spreadsheet": "filesystem.write",
    "create_word_document": "filesystem.write",
}

_CATEGORY_CAPABILITIES: dict[str, str] = {
    ToolCategory.MONITORING.value: "system.monitor",
    ToolCategory.WEB_RESEARCH.value: "web.search",
    ToolCategory.NEWS.value: "web.search",
    ToolCategory.WEATHER.value: "web.search",
    ToolCategory.FINANCE.value: "web.search",
    ToolCategory.CALCULATION.value: "compute.math",
    ToolCategory.DATETIME.value: "time.read",
    ToolCategory.OS_CONTROL.value: "system.control",
    ToolCategory.APP_CONTROL.value: "system.control",
    ToolCategory.DEVELOPER.value: "shell.execute",
    ToolCategory.FILE_SYSTEM.value: "filesystem.write",
    ToolCategory.TASK_MANAGER.value: "tasks.write",
    ToolCategory.PRODUCTIVITY.value: "memory.write",
    ToolCategory.COMMUNICATION.value: "email.send",
}


def capability_for_tool(tool: Tool) -> str:
    """The capability a skill needs to call ``tool``.

    Unmapped tools fall back to their category's most privileged capability;
    anything that looks like a third-party/MCP tool (high risk, network,
    mutating) maps to ``external.call``. Unknown → sensitive (fail closed).
    """
    if tool.name in TOOL_CAPABILITIES:
        return TOOL_CAPABILITIES[tool.name]
    cap = tool.capability
    if (
        cap is not None
        and cap.requires_network
        and (cap.modifies_system_state or cap.risk_level in ("high", "critical"))
    ):
        return "external.call"
    return _CATEGORY_CAPABILITIES.get(tool.category.value, "external.call")


def effective_tools(
    manifest: SkillManifest, granted: frozenset[str] | set[str], registry: ToolRegistry
) -> list[str]:
    """Tool names this skill may actually call right now (see module docstring)."""
    allowed: list[str] = []
    for name in manifest.tools:
        tool = registry.get(name)
        if tool is None:
            continue
        if capability_for_tool(tool) in granted:
            allowed.append(name)
    return allowed


def required_capabilities_for_tools(manifest: SkillManifest, registry: ToolRegistry) -> set[str]:
    """Capabilities the declared tools actually need (for validation)."""
    needed: set[str] = set()
    for name in manifest.tools:
        tool = registry.get(name)
        if tool is not None:
            needed.add(capability_for_tool(tool))
    return needed


def describe_capability(name: str) -> str:
    spec = CAPABILITIES.get(name)
    if spec is None:
        return f"{name} (unknown)"
    flag = " ⚠️ sensitive" if spec.sensitive else ""
    return f"{name} — {spec.description}{flag}"
