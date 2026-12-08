"""
Live skills eval: the shipped skills end to end with a real local model.

Every scenario goes through the production path: the container builds
``AmadeusService`` (model router → llama.cpp), ``handle_command`` picks skills
from the message, and the real graph, ToolExecutor and tools run. The
scenarios are offline (no web skills). The process pins a temp DATA_DIR and
SQLite DB and blanks cloud keys before importing ``src``, so tool side
effects (e.g. ``add_task``) land in a throwaway database.

Each scenario checks:

* **selection** - the skills recorded for the run equal the expected set;
* **status** - the run finished ``success`` (validation passed);
* **content** - simple, lenient markers that the answer did the job.

Content checks are deliberately coarse: this measures whether skills work on
a small local model, not prose quality.

    uv run python -m evals.skills_live_eval [--model Model/<file>.gguf] [--json out.json]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
# An answer that only reports failure is not content, whatever it mentions.
_GAVE_UP_RE = re.compile(
    r"(?i)^\W*(i don't know|i do not know|i couldn't|i could not|i was unable|unable to)"
)
_URL_RE = re.compile(r"https?://[^\s)\]>\"']+")
DEFAULT_MODEL = ROOT / "Model" / "Qwen_Qwen3-4B-Instruct-2507-Q4_K_M.gguf"

TRANSCRIPT = """\
Priya: The beta slipped a week because the payment provider changed their API.
Tom: I can update the integration by Thursday if someone reviews it Friday.
Priya: I'll review Friday. We also need release notes.
Sam: I'll draft the release notes by Wednesday. Do we tell customers about the delay?
Priya: Yes - Sam, send the customer email once the new date is confirmed.
Tom: Open question: do we keep the old API as a fallback? Nobody knows yet."""

NOTES = """\
- Battery A: 410 Wh/kg in lab cells, 800 cycles to 80% capacity (vendor data)
- Battery B: 300 Wh/kg, 3000 cycles, already in production cars since 2025
- Battery A costs ~2x per kWh today; vendor projects parity by 2029
- Independent test of A (one lab, 12 cells) reproduced 390 Wh/kg"""

STUDY = """\
A study of 212 adults who chose to drink 3+ cups of green tea daily found they
had 18% fewer colds over one winter than 190 adults who drank none (p=0.04).
Participants self-reported both tea intake and colds. Funded by a tea company."""

BUGGY = """\
def average(values):
    total = 0
    for v in values:
        total += v
    return total / len(values)


def find_user(users, name):
    for u in users:
        if u["name"] == name:
            return u
    return users[0]


def read_config(path):
    f = open(path)
    data = f.read()
    return eval(data)
"""


@dataclass
class Scenario:
    id: str
    message: str
    expect: list[str]
    markers: list[str] = field(default_factory=list)  # regexes; each must match
    min_chars: int = 40
    host_details: bool = False  # answer describes this machine: not saved


def scenarios(workspace: Path) -> list[Scenario]:
    code = workspace / "utils.py"
    code.write_text(BUGGY, encoding="utf-8")
    return [
        Scenario(
            "summarize-actions",
            f"Summarize this meeting transcript and list the action items:\n\n{TRANSCRIPT}",
            ["summarization"],
            [r"(?i)tom", r"(?i)release notes", r"(?i)sam"],
        ),
        Scenario(
            "report-from-notes",
            f"Write a report comparing the two batteries from these notes:\n\n{NOTES}",
            ["report-writing"],
            [r"(?i)battery a", r"(?i)battery b", r"(?i)cycle"],
            min_chars=200,
        ),
        Scenario(
            "evidence-appraisal",
            f"How strong is the evidence in this study?\n\n{STUDY}",
            ["scientific-critical-thinking"],
            [r"(?i)(observational|self[- ]report|confound|random|causal|funding|conflict)"],
        ),
        Scenario(
            "code-review",
            f"Review this code and identify bugs: {code}",
            ["code-review"],
            [r"(?i)(empty|zero|ZeroDivision|len\(values\))", r"(?i)eval"],
        ),
        Scenario(
            "diagnostics-workflow",
            "Run a full system health check",
            ["system-diagnostics"],
            [r"(?i)(cpu|memory|ram)"],
            host_details=True,
        ),
        Scenario(
            "task-planning",
            "Make a plan for moving our blog from WordPress to a static site generator",
            ["task-planning"],
            [r"(?m)^\s*(\d+[.)]|[-*])\s+\S"],
            min_chars=150,
        ),
        Scenario(
            "debugging-vendored",
            "Find the root cause: my pytest suite passes alone but test_cache fails "
            "when run after test_settings. What should I check first?",
            ["systematic-debugging"],
            [r"(?i)(state|shared|order|isolat|fixture|global)"],
        ),
        Scenario(
            "compose-summary-report",
            f"Give me an executive summary of these notes, then prepare a report:\n\n{NOTES}",
            ["summarization", "report-writing"],
            [r"(?i)battery"],
            min_chars=150,
        ),
        Scenario("no-skill-chitchat", "tell me a joke about compilers", [], []),
    ]


def network_scenarios() -> list[Scenario]:
    """Web skills; need internet (DuckDuckGo, no API key)."""
    url = r"https?://\S+"
    return [
        Scenario(
            "web-research",
            "Find sources on the latest developments in solid-state batteries",
            ["web-research"],
            [url, r"(?i)solid[- ]state"],
            min_chars=200,
        ),
        Scenario(
            "academic-research",
            "Find research papers on evaluating retrieval augmented generation",
            ["academic-research"],
            [
                r"https?://(arxiv\.org|doi\.org|www\.semanticscholar\.org|\S+)",
                r"(?i)(retrieval|RAG)",
            ],
            min_chars=200,
        ),
        Scenario(
            "fact-checking",
            "Fact check: is it true that the Great Wall of China is visible "
            "from space with the naked eye?",
            ["fact-checking"],
            [r"(?i)(false|myth|not visible|misleading|cannot be seen|isn't visible|is not)"],
        ),
        Scenario(
            "research-then-report",
            "Research the latest developments in autonomous robotics and prepare a report",
            ["web-research", "report-writing"],
            [url, r"(?i)robot"],
            min_chars=300,
        ),
    ]


def _isolate_env(model: Path) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="amadeus-skills-live-"))
    os.environ.update(
        DATABASE_URL=f"sqlite+aiosqlite:///{tmp}/eval.db",
        DATA_DIR=str(tmp),
        REDIS_URL="redis://127.0.0.1:1/0",
        TELEGRAM_BOT_TOKEN="",
        GEMINI_API_KEY="",
        GROQ_API_KEY="",
        TAVILY_API_KEY="",
        SENTRY_DSN="",
        EMAIL_ADDRESS="",
        EMAIL_APP_PASSWORD="",
        ENABLE_MCP="false",
        LOCAL_ONLY_MODE="true",
        ENABLE_INGRAPH_HITL="false",
        ENABLE_PROACTIVE_LOOP="false",
        ENABLE_AUTONOMOUS_LOOP="false",
        MODEL_DOWNLOAD_ENABLED="false",
        SKIP_CONFIG_VALIDATION="true",
        SECRET_KEY="eval-secret-key-32-chars-minimum-xxxx",
        SLM_MODEL_PATH=str(model),
    )
    return tmp


async def run(model: Path, only: list[str] | None = None, network: bool = False) -> dict[str, Any]:
    _isolate_env(model)
    from src.container import get_amadeus_service, get_skill_engine
    from src.core.config import get_settings
    from src.core.domain.context import RequestContext
    from src.core.domain.models import PermissionProfile
    from src.infra.persistence.database import init_db

    # Record every tool result so cited URLs can be checked against them.
    from src.infra.tools.base import ToolExecutor

    tool_text: list[str] = []
    original_execute = ToolExecutor.execute

    async def recording_execute(self: Any, tool: Any, args: Any, **kwargs: Any) -> Any:
        result = await original_execute(self, tool, args, **kwargs)
        tool_text.append(str(getattr(result, "result", "") or ""))
        return result

    ToolExecutor.execute = recording_execute  # type: ignore[method-assign]

    await init_db()
    service = get_amadeus_service()
    engine = get_skill_engine()
    if engine is None:
        raise RuntimeError("skill engine not built (ENABLE_SKILLS?)")
    workspace = get_settings().AGENT_WORKSPACE
    workspace.mkdir(parents=True, exist_ok=True)

    results = []
    cases = network_scenarios() if network else scenarios(workspace)
    for sc in cases:
        if only and sc.id not in only:
            continue
        session = f"live-{sc.id}"
        ctx = RequestContext(
            request_id=sc.id,
            session_id=session,
            user_id=session,
            permissions=PermissionProfile.STANDARD,
        )
        tool_text.clear()
        start = time.monotonic()
        try:
            answer = await service.handle_command(sc.message, context=ctx, source="eval")
            error = None
        except Exception as exc:  # report, keep going
            answer, error = "", f"{type(exc).__name__}: {exc}"
        seconds = time.monotonic() - start
        runs = engine.recorder.recent(session)
        run_ = runs[0] if runs else None
        got = list(run_.skills) if run_ else []
        status = run_.status if run_ else "no-skill"
        selection_ok = sorted(got) == sorted(sc.expect)
        missing = [m for m in sc.markers if not re.search(m, answer or "")]
        gave_up = bool(_GAVE_UP_RE.search((answer or "")[:200]))
        content_ok = (
            not gave_up and not missing and len(answer or "") >= (sc.min_chars if sc.expect else 1)
        )
        run_ok = status == "success" if sc.expect else run_ is None
        cited = sorted({u.rstrip(").,;]>*'\"") for u in _URL_RE.findall(answer or "")})
        seen = "\n".join(tool_text)
        grounded = [u for u in cited if u in seen]
        results.append(
            {
                "id": sc.id,
                "expect": sc.expect,
                "got": got,
                "status": status,
                "selection_ok": selection_ok,
                "run_ok": run_ok,
                "content_ok": content_ok,
                "missing_markers": missing,
                "seconds": round(seconds, 1),
                "cited_urls": len(cited),
                "grounded_urls": len(grounded),
                "ungrounded": [u for u in cited if u not in grounded],
                "tools": [t for s in (run_.steps if run_ else []) for t in s.tools_used],
                "answer_chars": len(answer or ""),
                "answer": "[omitted: host details]" if sc.host_details else (answer or "")[:1500],
                "error": error,
            }
        )
        r = results[-1]
        print(
            f"[{sc.id}] skills={got} status={status} sel={r['selection_ok']} "
            f"content={r['content_ok']} urls={r['grounded_urls']}/{r['cited_urls']} "
            f"{r['seconds']}s",
            flush=True,
        )

    n = len(results)
    return {
        "model": model.name,
        "n": n,
        "selection_ok": sum(r["selection_ok"] for r in results),
        "run_ok": sum(r["run_ok"] for r in results),
        "content_ok": sum(r["content_ok"] for r in results),
        "all_ok": sum(r["selection_ok"] and r["run_ok"] and r["content_ok"] for r in results),
        "cited_urls": sum(r["cited_urls"] for r in results),
        "grounded_urls": sum(r["grounded_urls"] for r in results),
        "seconds_total": round(sum(r["seconds"] for r in results), 1),
        "results": results,
    }


def main() -> int:
    import logging

    logging.disable(logging.WARNING)
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=Path, default=DEFAULT_MODEL)
    parser.add_argument("--only", nargs="*")
    parser.add_argument("--json", type=Path)
    parser.add_argument(
        "--network",
        action="store_true",
        help="run the web-skill scenarios (needs internet) instead",
    )
    args = parser.parse_args()
    if not args.model.exists():
        print(f"model not found: {args.model}", file=sys.stderr)
        return 2
    report = asyncio.run(run(args.model.resolve(), args.only, args.network))
    print(
        f"\n{report['model']}: selection {report['selection_ok']}/{report['n']}  "
        f"run {report['run_ok']}/{report['n']}  content {report['content_ok']}/{report['n']}  "
        f"all {report['all_ok']}/{report['n']}  ({report['seconds_total']}s)"
    )
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
