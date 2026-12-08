"""
Skill Runtime — executes one or more skills for a request.

Execution model
---------------
1. **Resolve**: expand dependencies and order the skills
   (``SkillRegistry.resolve``: dependencies first, then gather → analyze →
   produce).
2. **Authorise**: every capability a skill requests must be granted. If one
   is not, nothing runs; the user gets a permission request listing the exact
   ``/skill grant`` commands. Skills never escalate on their own.
3. **Execute each step**:
   * ``workflow`` skills run their declared tool calls in order through the
     existing :class:`ToolExecutor`. No LLM is involved, so they work with no
     model loaded.
   * ``guided`` skills run inside the existing LangGraph agent
     (``AmadeusGraph.ainvoke(skill_step=…)``). The expert loop is limited to
     the skill's granted tools and sees the skill's fenced instructions plus
     earlier steps' results, rendered as untrusted data.
   Every tool call still passes the permission profile check, the tool's own
   confirmation requirement and the taint gate. The taint gate stays armed
   across steps once a step consumed web, email or third-party content.
4. **Validate**: the declared output checks run, plus failure-message
   detection. A guided step that fails validation is retried once with
   feedback.
5. **Record**: the observability recorder logs activation, reasons, steps,
   tool names, timings, validation and permission requests.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from src.app.services.skills.loader import SKILL_POLICY_NOTICE
from src.app.services.skills.permissions import capability_for_tool, describe_capability
from src.app.services.skills.registry import SkillDependencyError
from src.core.domain.skills import (
    OutputValidation,
    SkillMode,
    SkillRecord,
    SkillSelection,
    SkillStage,
)
from src.core.prompt_safety import UNTRUSTED_DATA_NOTICE, wrap_untrusted, wrap_user_task
from src.infra.tools.base import reported_failure


if TYPE_CHECKING:
    from src.app.services.agent_loop import AmadeusGraph
    from src.app.services.skills.confirm import SkillConfirmer
    from src.app.services.skills.discovery import SkillMatcher
    from src.app.services.skills.loader import SkillLoader
    from src.app.services.skills.observability import SkillExecutionRecorder, SkillRun
    from src.app.services.skills.registry import SkillRegistry
    from src.core.domain.context import RequestContext
    from src.infra.tools.base import ToolExecutor


logger = logging.getLogger(__name__)

ProgressCallback = Callable[[str], Awaitable[None]]

# Capabilities whose tools return attacker-influenced content.
_TAINTING_CAPABILITIES = {"web.search", "web.fetch", "email.read", "external.call"}
_PLACEHOLDER_RE = re.compile(r"\{(input|prior|steps\.([a-z0-9_-]+)\.output)\}")
# Generic answers AmadeusGraph's synthesize node substitutes when a step
# produced nothing usable. For a skill step these mean failure, not success.
_GRAPH_FALLBACK_ANSWERS = frozenset(
    {
        "I couldn't find relevant information for your request.",
        "I encountered errors while processing your request.",
    }
)
_MAX_SCRIPT_BYTES = 64 * 1024
# Context the write pass may spend on earlier steps / tool results (chars).
# With a 2,400-char skill block this stays well inside a 4k-token model.
_PRIOR_CHARS = 2500
_OBSERVATION_CHARS = 3500
_PLACEHOLDERS = frozenset(
    {"", "task complete", "task completed", "done", "completed", "finished", "ok", "n/a"}
)


def _is_placeholder(text: str) -> bool:
    """An answer that says nothing (a model's 'Task complete', a graph fallback)."""
    norm = text.strip().strip(".!").lower()
    return norm in _PLACEHOLDERS or text.strip() in _GRAPH_FALLBACK_ANSWERS


def _is_tool_dump(text: str, observations: list[str], tools_used: list[str]) -> bool:
    """True when the graph's answer was not written by the model.

    Without a FINISH answer, AmadeusGraph's synthesize node joins the raw
    tool results, and the keyword fallback answers with the tool names. Both
    are fine for a one-shot tool request and useless as a skill's answer.
    """
    if not tools_used:
        return False
    # Remove every observation body; if nothing but whitespace is left, the
    # "answer" was assembled from tool output (whichever node joined it).
    rest = text
    bodies = [o.split(":", 1)[1].strip() for o in observations if ":" in o]
    for body in sorted((b for b in bodies if b), key=len, reverse=True):
        rest = rest.replace(body, "")
    if bodies and not rest.strip():
        return True
    names = {n.strip() for n in text.split(";")}
    return bool(names) and names <= set(tools_used)


def _unwrap_answer(raw: str) -> str:
    """Models used to the JSON tool loop sometimes answer ``{"tool": "FINISH",
    "args": {"answer": ...}}`` even when asked for prose; take the answer out."""
    text = raw.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
    candidate = fence.group(1) if fence else text
    if candidate.startswith("{") and candidate.endswith("}"):
        try:
            data = json.loads(candidate)
        except ValueError:
            return text
        if isinstance(data, dict):
            nested = data.get("args")
            args: dict[str, Any] = nested if isinstance(nested, dict) else data
            for key in ("answer", "final_answer", "response", "text"):
                value = args.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            if "tool" in data or "args" in data:
                return ""  # a tool-loop reply with no answer in it
    return text


_STEP_OUTPUT_CHARS = 6000


@dataclass
class SkillOutcome:
    status: str  # success | failed | permission_required | validation_failed | unavailable
    text: str
    skills: list[str] = field(default_factory=list)
    run_id: str | None = None
    tools_used: list[str] = field(default_factory=list)
    permission_requests: list[tuple[str, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "success"


def validate_output(text: str, rules: OutputValidation) -> list[str]:
    """Return human-readable validation failures (empty = valid)."""
    problems: list[str] = []
    stripped = (text or "").strip()
    if len(stripped) < rules.min_chars:
        problems.append(f"output shorter than {rules.min_chars} characters")
    if rules.max_chars is not None and len(stripped) > rules.max_chars:
        problems.append(f"output longer than {rules.max_chars} characters")
    lowered = stripped.lower()
    for needle in rules.must_include:
        if needle.lower() not in lowered:
            problems.append(f"missing required content: {needle!r}")
    for needle in rules.must_not_include:
        if needle.lower() in lowered:
            problems.append(f"contains forbidden content: {needle!r}")
    if stripped and reported_failure(stripped):
        problems.append("output is a failure message")
    return problems


class SkillRuntime:
    def __init__(
        self,
        registry: SkillRegistry,
        matcher: SkillMatcher,
        loader: SkillLoader,
        recorder: SkillExecutionRecorder,
        *,
        graph: AmadeusGraph | None,
        tool_executor: ToolExecutor,
        auto_activate: bool = True,
        instruction_budget: int = 2400,
        retry_on_validation_failure: bool = True,
        step_timeout: float = 300.0,
    ) -> None:
        self.registry = registry
        self.matcher = matcher
        self.loader = loader
        self.recorder = recorder
        self.graph = graph
        self.tool_executor = tool_executor
        self.auto_activate = auto_activate
        self.instruction_budget = instruction_budget
        self.retry_on_validation_failure = retry_on_validation_failure
        self.step_timeout = step_timeout
        self._progress: dict[str, ProgressCallback] = {}
        # Optional LLM confirmation of uncertain meaning-based matches.
        self.confirmer: SkillConfirmer | None = None

    # ------------------------------------------------------------------
    # Progress channel (per session, like confirmation callbacks)
    # ------------------------------------------------------------------

    def register_progress(self, session_id: str, callback: ProgressCallback) -> None:
        if session_id:
            self._progress[session_id] = callback

    def unregister_progress(self, session_id: str) -> None:
        self._progress.pop(session_id, None)

    async def _notify(self, session_id: str, message: str) -> None:
        callback = self._progress.get(session_id)
        if callback is None:
            return
        try:
            await callback(message)
        except Exception:
            logger.debug("skill progress callback failed", exc_info=True)

    # ------------------------------------------------------------------
    # Entry points
    # ------------------------------------------------------------------

    def select(self, text: str) -> SkillSelection | None:
        selection = self.matcher.select(text)
        if selection is None:
            return None
        if not selection.explicit and not self.auto_activate:
            return None
        return selection

    async def maybe_handle(self, text: str, context: RequestContext) -> SkillOutcome | None:
        """Run skills if the request selects any; None → normal routing."""
        selection = self.select(text)
        if selection is None:
            selection = await self._confirmed_selection(text)
        if selection is None:
            return None
        return await self.run(
            list(selection.skills),
            text,
            context,
            selection="explicit" if selection.explicit else "auto",
            reasons=selection.reasons,
        )

    async def _confirmed_selection(self, text: str) -> SkillSelection | None:
        """An uncertain meaning-based match the LLM confirms, else None."""
        if self.confirmer is None or not self.auto_activate:
            return None
        candidate = self.matcher.uncertain_candidate(text)
        if candidate is None:
            return None
        record = self.registry.get(candidate.name)
        if record is None or not await self.confirmer.confirm(text, record.manifest):
            return None
        reason = f"meaning match p={candidate.probability:.2f}, confirmed by the model"
        return SkillSelection(
            (candidate.name,), {candidate.name: reason}, {candidate.name: candidate.probability}
        )

    async def run(
        self,
        names: list[str],
        task: str,
        context: RequestContext,
        *,
        selection: str = "command",
        reasons: dict[str, str] | None = None,
    ) -> SkillOutcome:
        reasons = dict(reasons or dict.fromkeys(names, "requested"))

        # 1. Resolve dependencies / order.
        try:
            order = self.registry.resolve(names)
        except SkillDependencyError as exc:
            return SkillOutcome("unavailable", f"I can't run that skill: {exc}.", list(names))
        records: list[SkillRecord] = [r for r in (self.registry.get(n) for n in order) if r]
        for name in order:
            reasons.setdefault(name, "dependency")

        run = self.recorder.start(context.session_id, order, selection, reasons, task)

        # 2. Authorise: every requested capability must already be granted.
        missing = [(r.name, cap) for r in records for cap in r.missing_grants]
        if missing:
            run.permission_requests = [f"{s}:{c}" for s, c in missing]
            await self.recorder.finish(run, "permission_required")
            lines = ["This needs permissions that haven't been granted yet:"]
            for skill, cap in missing:
                lines.append(f"• {skill}: {describe_capability(cap)}")
            lines.append("")
            lines.extend(f"/skill grant {skill} {cap}" for skill, cap in missing)
            return SkillOutcome(
                "permission_required",
                "\n".join(lines),
                order,
                run.run_id,
                permission_requests=missing,
            )

        needs_llm = [r.name for r in records if r.manifest.mode is SkillMode.GUIDED]
        if needs_llm and (self.graph is None or self.graph.llm_generate is None):
            await self.recorder.finish(run, "unavailable")
            return SkillOutcome(
                "unavailable",
                f"The skill(s) {', '.join(needs_llm)} need a language model, and none is "
                "configured.",
                order,
                run.run_id,
            )

        # 3. Execute.
        prior: list[str] = []
        outputs: list[tuple[SkillRecord, str]] = []
        tools_used: list[str] = []
        tainted = False
        total = len(records)
        for index, record in enumerate(records, start=1):
            if total > 1:
                await self._notify(context.session_id, f"⏳ Step {index}/{total}: {record.name}")
            step = self.recorder.step(run, record.name, record.manifest.mode.value)
            try:
                if record.manifest.mode is SkillMode.WORKFLOW:
                    text, used, ok, error = await self._run_workflow(record, task, prior, context)
                    problems = validate_output(text, record.manifest.validation) if ok else []
                else:
                    text, used, ok, error, problems = await self._run_guided(
                        record, task, prior, context, run, index, tainted
                    )
            except Exception as exc:  # defensive: a bug must not kill the transport
                logger.exception("skill step %s crashed", record.name)
                text, used, ok, error, problems = "", [], False, type(exc).__name__, []

            self.recorder.end_step(
                step, success=ok and not problems, tools_used=used, error=error, validation=problems
            )
            tools_used.extend(used)
            if not ok:
                await self.recorder.finish(run, "failed")
                partial = self._compose(outputs) if outputs else ""
                message = f"The {record.name} skill couldn't finish: {error or 'unknown error'}."
                if partial:
                    message += f"\n\nPartial results:\n{partial}"
                return SkillOutcome("failed", message, order, run.run_id, tools_used)
            if problems:
                await self.recorder.finish(run, "validation_failed")
                return SkillOutcome(
                    "validation_failed",
                    f"{text}\n\n⚠️ The {record.name} skill's output did not pass its checks: "
                    f"{'; '.join(problems)}.",
                    order,
                    run.run_id,
                    tools_used,
                )
            outputs.append((record, text))
            prior.append(f"[{record.name}] {text[:_STEP_OUTPUT_CHARS]}")
            tainted = tainted or self._taints(record, used)

        await self.recorder.finish(run, "success")
        return SkillOutcome("success", self._compose(outputs), order, run.run_id, tools_used)

    # ------------------------------------------------------------------
    # Guided (LLM) steps — through the existing agent graph
    # ------------------------------------------------------------------

    async def _run_guided(
        self,
        record: SkillRecord,
        task: str,
        prior: list[str],
        context: RequestContext,
        run: SkillRun,
        index: int,
        tainted: bool,
    ) -> tuple[str, list[str], bool, str | None, list[str]]:
        """Act (graph, tools) then write (plain-text generation).

        Small models do tool selection well in the graph's JSON loop but write
        poor long answers inside a JSON string. So:

        * a step with tools runs the graph; a usable answer that passes the
          skill's checks is returned as is;
        * otherwise - and always for instruction-only steps - one plain-text
          call writes the answer from the skill instructions, the task, earlier
          steps and the tool observations, with one retry on failed checks.
        """
        assert self.graph is not None
        manifest = record.manifest
        tools = self.registry.tools_for(manifest.name)
        block = self.loader.render(manifest, self.instruction_budget)
        used: list[str] = []
        observations: list[str] = []
        problems: list[str] = []

        if tools:
            skill_step = {
                "name": manifest.name,
                "tools": tools,
                "block": block,
                "expert": manifest.expert,
                "max_iterations": manifest.max_iterations,
                "require_tools": manifest.require_tools,
            }
            result = await asyncio.wait_for(
                self.graph.ainvoke(
                    task=task,
                    context=context,
                    skill_step=skill_step,
                    prior_results=prior,
                    thread_id=f"{context.session_id}:skill:{run.run_id}:{index}",
                    untrusted_context=tainted,
                ),
                timeout=self.step_timeout,
            )
            used.extend(result.tools_used)
            if result.requires_hitl:
                return (
                    "",
                    used,
                    False,
                    "paused waiting for approval (in-graph HITL is not supported for skills)",
                    [],
                )
            observations = [
                o for o in result.observations if not o.startswith("FINISH:") and o.strip()
            ]
            draft = result.final_answer.strip()
            if (
                result.success
                and not _is_placeholder(draft)
                and not _is_tool_dump(draft, result.observations, result.tools_used)
            ):
                problems = validate_output(draft, manifest.validation)
                if not problems:
                    return draft, used, True, None, []
                logger.info("skill %s output failed validation: %s", manifest.name, problems)

        if self.graph.llm_generate is None:
            return "", used, False, "no language model is available to write the answer", []

        attempts = 2 if self.retry_on_validation_failure else 1
        text = ""
        for _ in range(attempts):
            prompt = self._write_prompt(block, task, prior, observations, problems)
            try:
                raw = await asyncio.wait_for(
                    self.graph.llm_generate(prompt), timeout=self.step_timeout
                )
            except TimeoutError:
                return "", used, False, "timed out writing the answer", []
            text = _unwrap_answer(str(raw or ""))
            if _is_placeholder(text):
                problems = ["no usable answer was written"]
                continue
            problems = validate_output(text, manifest.validation)
            if not problems:
                return text, used, True, None, []
            logger.info("skill %s output failed validation: %s", manifest.name, problems)
        if _is_placeholder(text):
            return "", used, False, "no answer produced", []
        return text, used, True, None, problems

    @staticmethod
    def _write_prompt(
        block: str,
        task: str,
        prior: list[str],
        observations: list[str],
        problems: list[str],
    ) -> str:
        parts = [
            "You are Amadeus AI, a careful personal assistant.",
            UNTRUSTED_DATA_NOTICE,
            SKILL_POLICY_NOTICE.replace(
                " Only the tools listed below exist for this step.",
                " No tools are available in this step.",
            ),
            block,
        ]
        if prior:
            joined = "\n\n".join(prior)
            parts.append(
                "Results of earlier steps:\n"
                + wrap_untrusted(
                    joined[-_PRIOR_CHARS:], source="previous_step", max_chars=_PRIOR_CHARS
                )
            )
        if observations:
            joined = "\n\n".join(observations)
            parts.append(
                "Tool results gathered for this task:\n"
                + wrap_untrusted(
                    joined[-_OBSERVATION_CHARS:], source="tool", max_chars=_OBSERVATION_CHARS
                )
            )
        if observations or prior:
            parts.append(
                "Cite a URL only if it appears verbatim in the results above; never build, "
                "shorten or guess a link. If a source has no URL there, name it without one."
            )
        parts.append("Task:\n" + wrap_user_task(task))
        if problems:
            parts.append(
                "A previous answer did not meet the skill's output checks: "
                + "; ".join(problems)
                + ". Fix that in this answer."
            )
        parts.append(
            "Follow the skill instructions and write the complete final answer for the user "
            "now, in plain text or Markdown. Do not reply with JSON, do not describe what you "
            "would do, and do not claim actions that the tool results do not show."
        )
        return "\n\n".join(parts)

    # ------------------------------------------------------------------
    # Deterministic workflow steps — no LLM
    # ------------------------------------------------------------------

    async def _run_workflow(
        self, record: SkillRecord, task: str, prior: list[str], context: RequestContext
    ) -> tuple[str, list[str], bool, str | None]:
        manifest = record.manifest
        allowed = set(self.registry.tools_for(manifest.name))
        outputs: dict[str, str] = {}
        used: list[str] = []
        prior_text = "\n\n".join(prior)

        for step in manifest.workflow:
            if step.script:
                tool_name = "execute_python_script"
                code = self._read_script(record, step.script)
                if code is None:
                    return "", used, False, f"script {step.script} is missing or too large"
                args: dict[str, Any] = {"code": f"SKILL_INPUT = {task!r}\n{code}"}
                permitted = "code.execute" in record.granted
            else:
                tool_name = step.tool or ""
                args = {k: _render(v, task, prior_text, outputs) for k, v in step.args.items()}
                permitted = tool_name in allowed

            tool = self.tool_executor_tool(tool_name)
            if tool is None or not permitted:
                reason = (
                    "not available" if tool is None else "not permitted (capability not granted)"
                )
                if step.optional:
                    outputs[step.id] = f"(skipped: {tool_name} {reason})"
                    continue
                return "", used, False, f"step '{step.id}': {tool_name} is {reason}"

            from src.app.services.tool_dispatcher import ToolDispatcher

            timeout = ToolDispatcher.TOOL_TIMEOUTS.get(tool_name, ToolDispatcher.DEFAULT_TIMEOUT)
            try:
                result = await asyncio.wait_for(
                    self.tool_executor.execute(tool, args, context=context), timeout=timeout
                )
            except TimeoutError:
                result = None
            if result is None or not result.success:
                error = "timed out" if result is None else result.error_message
                if step.optional:
                    outputs[step.id] = f"(unavailable: {error})"
                    continue
                return "", used, False, f"step '{step.id}' ({tool_name}) failed: {error}"
            used.append(tool_name)
            outputs[step.id] = str(result.result)[:_STEP_OUTPUT_CHARS]

        if manifest.output_template:
            text = _render(manifest.output_template, task, prior_text, outputs)
        else:
            text = "\n\n".join(outputs.values())
        return text.strip(), used, True, None

    def tool_executor_tool(self, name: str) -> Any:
        return self.registry.tool_registry.get(name)

    @staticmethod
    def _read_script(record: SkillRecord, relpath: str) -> str | None:
        root = record.manifest.path.resolve()
        target = record.manifest.path / relpath
        if target.is_symlink():
            return None
        resolved = target.resolve()
        if not resolved.is_relative_to(root / "scripts") or not resolved.is_file():
            return None
        if resolved.stat().st_size > _MAX_SCRIPT_BYTES:
            return None
        return resolved.read_text(encoding="utf-8", errors="replace")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _taints(self, record: SkillRecord, used: list[str]) -> bool:
        if not record.manifest.source.authored_by_amadeus:
            return True
        for name in used:
            tool = self.registry.tool_registry.get(name)
            if tool is not None and capability_for_tool(tool) in _TAINTING_CAPABILITIES:
                return True
        return False

    @staticmethod
    def _compose(outputs: list[tuple[SkillRecord, str]]) -> str:
        if not outputs:
            return ""
        if len(outputs) == 1:
            return outputs[0][1]
        # A pipeline ending in a "produce" step already folds in earlier results.
        last_record, last_text = outputs[-1]
        if last_record.manifest.stage is SkillStage.PRODUCE:
            return last_text
        return "\n\n".join(f"**{r.name}**\n{t}" for r, t in outputs)


def _render(template: str, task: str, prior: str, outputs: dict[str, str]) -> str:
    """Substitute ``{input}``, ``{prior}`` and ``{steps.<id>.output}`` only.

    Deliberately not ``str.format``: no attribute/index access, and unknown
    placeholders are left as literal text.
    """

    def sub(match: re.Match[str]) -> str:
        if match.group(1) == "input":
            return task
        if match.group(1) == "prior":
            return prior
        return outputs.get(match.group(2) or "", match.group(0))

    return _PLACEHOLDER_RE.sub(sub, template)
