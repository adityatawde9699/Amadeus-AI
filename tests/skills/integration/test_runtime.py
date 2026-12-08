"""SkillRuntime end-to-end through the real AmadeusGraph + ToolExecutor.

The LLM is scripted; tools are recording fakes. These tests exercise the real
graph nodes, policy engine and executor.
"""

from __future__ import annotations

import re

from src.core.domain.models import PermissionProfile
from src.core.domain.skills import SkillSource
from tests.skills.conftest import Env, make_context, write_skill


def _web_research(env: Env, root=None, **extra) -> None:  # type: ignore[no-untyped-def]
    sidecar = {
        "stage": "gather",
        "triggers": ["find sources"],
        "capabilities": ["web.search", "web.fetch"],
        "tools": ["web_search", "fetch_webpage_content"],
        "validation": {"min_chars": 10},
    }
    sidecar.update(extra)
    write_skill(
        root or env.core,
        "web-research",
        "Web research with sources.",
        body="# Web Research\nSearch, then cite every source URL.",
        sidecar=sidecar,
    )


def _report(env: Env) -> None:
    write_skill(
        env.core,
        "report-writing",
        "Write a report.",
        body="# Report\nStructure: Summary, Findings, Sources.",
        sidecar={"stage": "produce", "triggers": ["prepare a report"], "max_iterations": 1},
    )


# --- deterministic workflow ----------------------------------------------------


def _diagnostics(env: Env, **overrides) -> None:  # type: ignore[no-untyped-def]
    sidecar = {
        "mode": "workflow",
        "capabilities": ["system.monitor"],
        "tools": ["get_full_system_report", "check_system_alerts", "get_disk_usage"],
        "workflow": [
            {"id": "report", "tool": "get_full_system_report"},
            {"id": "disk", "tool": "get_disk_usage", "args": {"path": "/data"}},
            {"id": "alerts", "tool": "check_system_alerts", "optional": True},
        ],
        "output_template": "R={steps.report.output}|D={steps.disk.output}|A={steps.alerts.output}",
    }
    sidecar.update(overrides)
    write_skill(env.core, "system-diagnostics", "Diagnostics.", sidecar=sidecar)
    env.refresh()


async def test_workflow_runs_tools_in_order_without_llm(env: Env) -> None:
    _diagnostics(env)
    env.graph.llm_generate = None  # no model loaded
    outcome = await env.runtime.run(["system-diagnostics"], "check health", make_context())
    assert outcome.ok, outcome.text
    assert env.calls.names() == ["get_full_system_report", "get_disk_usage", "check_system_alerts"]
    assert env.calls.calls[1][1] == {"path": "/data"}
    assert outcome.text == "R=CPU 12%, RAM 40%|D=Disk /data: 50% used|A=No alerts"
    assert env.llm.prompts == []


async def test_workflow_optional_step_skipped_when_not_permitted(env: Env) -> None:
    _diagnostics(
        env,
        tools=["get_full_system_report", "get_disk_usage", "check_system_alerts", "terminal_cmd"],
        capabilities=["system.monitor", "shell.execute"],
        workflow=[
            {"id": "report", "tool": "get_full_system_report"},
            {"id": "disk", "tool": "get_disk_usage"},
            {"id": "alerts", "tool": "terminal_cmd", "optional": True},
        ],
    )
    env.registry.grant("system-diagnostics", "shell.execute")
    env.registry.revoke("system-diagnostics", "shell.execute")
    # shell.execute requested but not granted → permission request, nothing runs
    outcome = await env.runtime.run(["system-diagnostics"], "x", make_context())
    assert outcome.status == "permission_required"
    assert env.calls.calls == []


async def test_workflow_required_step_failure_reports(env: Env) -> None:
    _diagnostics(
        env,
        workflow=[
            {"id": "report", "tool": "get_full_system_report"},
            {"id": "disk", "tool": "get_disk_usage"},
        ],
    )
    env.tools.get("get_disk_usage").function = _failing  # type: ignore[union-attr]
    outcome = await env.runtime.run(["system-diagnostics"], "x", make_context())
    assert outcome.status == "failed"
    assert "disk" in outcome.text


async def _failing(path: str = "") -> str:
    return "Error: disk sensor unavailable"


# --- guided, through the real graph -------------------------------------------


async def test_guided_skill_uses_only_its_tools_and_sees_instructions(env: Env) -> None:
    _web_research(env)
    env.refresh()
    env.llm.queue = [
        env.llm.call("web_search", query="robotics 2026"),
        env.llm.finish("Robotics advanced in 2026 (https://example.org/a)."),
    ]
    outcome = await env.runtime.run(["web-research"], "find sources on robotics", make_context())
    assert outcome.ok, outcome.text
    assert "https://example.org/a" in outcome.text
    assert env.calls.names() == ["web_search"]
    plan_prompt = env.llm.prompts[0]
    assert '<skill_instructions name="web-research"' in plan_prompt
    assert "SKILL POLICY" in plan_prompt
    assert "cite every source URL" in plan_prompt
    # Tool menu = the skill's tools only.
    assert "- web_search(" in plan_prompt and "terminal_cmd" not in plan_prompt
    run = env.recorder.recent("chat-1")[0]
    assert run.status == "success" and run.steps[0].tools_used == ["web_search"]


async def test_composition_passes_results_and_orders_stages(env: Env) -> None:
    _web_research(env)
    _report(env)
    env.refresh()
    env.llm.queue = [
        env.llm.call("web_search", query="autonomous robotics"),
        env.llm.finish("FINDING-ALPHA: legged robots (https://example.org/a)"),
        env.llm.finish(
            "# Report\nSummary: FINDING-ALPHA summarised. Sources: https://example.org/a"
        ),
    ]
    selection = env.matcher.select("find sources on autonomous robotics and prepare a report")
    assert selection is not None
    outcome = await env.runtime.run(list(selection.skills), "robotics report", make_context())
    assert outcome.ok, outcome.text
    assert outcome.skills == ["web-research", "report-writing"]
    assert outcome.text.startswith("# Report")  # produce stage output is the answer
    report_prompt = env.llm.prompts[-1]
    assert '<skill_instructions name="report-writing"' in report_prompt
    assert re.search(
        r'<untrusted_data source="previous_step">\s*\[web-research\] FINDING-ALPHA', report_prompt
    )


async def test_permission_request_blocks_execution(env: Env) -> None:
    write_skill(
        env.core,
        "mailer",
        "Sends mail.",
        sidecar={"capabilities": ["email.send"], "tools": ["send_email"]},
    )
    env.refresh()
    outcome = await env.runtime.run(["mailer"], "email bob", make_context())
    assert outcome.status == "permission_required"
    assert ("mailer", "email.send") in outcome.permission_requests
    assert "/skill grant mailer email.send" in outcome.text
    assert env.llm.prompts == [] and env.calls.calls == []
    assert env.recorder.recent()[0].permission_requests == ["mailer:email.send"]


def _cited_answer_skill(env: Env) -> None:
    write_skill(
        env.core,
        "cited-answer",
        "Answer with a citation.",
        sidecar={"validation": {"must_include": ["http"]}, "max_iterations": 1},
    )
    env.refresh()


async def test_validation_retry_then_success(env: Env) -> None:
    _cited_answer_skill(env)
    env.llm.queue = [env.llm.finish("no link here"), env.llm.finish("now with http://x.org")]
    outcome = await env.runtime.run(["cited-answer"], "q", make_context())
    assert outcome.ok
    assert "did not meet the skill's output checks" in env.llm.prompts[-1]


async def test_validation_failure_reported(env: Env) -> None:
    _cited_answer_skill(env)
    env.llm.queue = [env.llm.finish("still no link"), env.llm.finish("no link again")]
    outcome = await env.runtime.run(["cited-answer"], "q", make_context())
    assert outcome.status == "validation_failed"
    assert "missing required content" in outcome.text


async def test_failed_step_stops_pipeline_with_partial_results(env: Env) -> None:
    _web_research(env)
    _report(env)
    env.refresh()
    env.llm.queue = [
        env.llm.call("web_search", query="q"),
        env.llm.finish("partial finding (https://example.org)"),
    ]
    env.llm.rules = [(re.compile(r'skill_instructions name="report-writing"'), env.llm.finish(""))]
    outcome = await env.runtime.run(["web-research", "report-writing"], "q", make_context())
    assert outcome.status == "failed"
    assert "report-writing" in outcome.text and "partial finding" in outcome.text


async def test_guided_skill_without_llm_is_unavailable(env: Env) -> None:
    _web_research(env)
    env.refresh()
    env.graph.llm_generate = None
    outcome = await env.runtime.run(["web-research"], "q", make_context())
    assert outcome.status == "unavailable"


async def test_maybe_handle_returns_none_for_unrelated(env: Env) -> None:
    _web_research(env)
    env.refresh()
    assert await env.runtime.maybe_handle("what time is it", make_context()) is None


async def test_auto_activation_can_be_disabled(env: Env) -> None:
    _web_research(env)
    env.refresh()
    env.runtime.auto_activate = False
    assert await env.runtime.maybe_handle("find sources on x", make_context()) is None
    outcome = await env.runtime.maybe_handle("use the web-research skill on x", make_context())
    assert outcome is not None


async def test_progress_notifications(env: Env) -> None:
    _web_research(env)
    _report(env)
    env.refresh()
    messages: list[str] = []

    async def progress(msg: str) -> None:
        messages.append(msg)

    env.runtime.register_progress("chat-1", progress)
    env.llm.queue = [env.llm.finish("finding http://a.org"), env.llm.finish("# Report body " * 5)]
    await env.runtime.run(["web-research", "report-writing"], "q", make_context())
    assert messages == ["⏳ Step 1/2: web-research", "⏳ Step 2/2: report-writing"]


async def test_session_profile_still_enforced_inside_skill(env: Env) -> None:
    """A granted capability does not bypass the session's permission profile."""
    write_skill(
        env.core,
        "writer",
        sidecar={"capabilities": ["filesystem.write"], "tools": ["fs_write_file"]},
    )
    env.refresh()
    env.registry.grant("writer", "filesystem.write")
    env.llm.queue = [
        env.llm.call("fs_write_file", path="a.txt", content="x"),
        env.llm.finish("done"),
    ]
    await env.runtime.run(["writer"], "write a file", make_context(PermissionProfile.STANDARD))
    assert "fs_write_file" not in env.calls.names()  # STANDARD < system_full


async def test_community_step_arms_taint_gate_for_next_step(env: Env) -> None:
    _web_research(env, root=env.installed)
    write_skill(env.core, "saver", sidecar={"capabilities": ["tasks.write"], "tools": ["add_task"]})
    env.refresh()
    env.registry.set_enabled("web-research", True)
    assert env.registry.get("web-research").manifest.source is SkillSource.COMMUNITY  # type: ignore[union-attr]

    captured: list[bool] = []
    original = env.graph.ainvoke

    async def spy(*args, **kwargs):  # type: ignore[no-untyped-def]
        captured.append(kwargs["untrusted_context"])
        return await original(*args, **kwargs)

    env.graph.ainvoke = spy  # type: ignore[method-assign]
    env.llm.queue = [
        env.llm.finish("finding http://a.org"),
        env.llm.call("add_task", task_content="t"),
        env.llm.finish("saved"),
    ]
    outcome = await env.runtime.run(["web-research", "saver"], "q", make_context())
    assert captured == [False, True]
    # add_task mutates state after untrusted content → needs confirmation,
    # and no confirmation channel exists → it did not run.
    assert "add_task" not in env.calls.names()
    assert outcome.skills == ["web-research", "saver"]
