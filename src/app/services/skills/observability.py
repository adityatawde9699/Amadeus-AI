"""
Skill observability — what ran, why, with which tools, how long, and whether
the output validated.

Records are kept in a bounded in-memory ring (always) and persisted to the
``skill_executions`` table when a database is available (best effort; a DB
failure never fails a skill run). Prometheus counters/histograms are updated
per step.

Privacy: tool *names* only (never arguments), no tool outputs, and the user's
request is stored as a short, redacted preview.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any


logger = logging.getLogger(__name__)

_PREVIEW_CHARS = 80
_SECRET_RES = (
    re.compile(r"\b(sk|pk|rk|ghp|gho|ghs|xox[abp]|glpat|AKIA)[-_A-Za-z0-9]{8,}"),
    re.compile(r"\b(bearer|token|password|passwd|secret|api[_-]?key)\s*[:=]\s*\S+", re.I),
    re.compile(r"\b\d{9,}\b"),  # account / chat / card-like numbers
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
)


def redact(text: str, limit: int = _PREVIEW_CHARS) -> str:
    out = text.strip().replace("\n", " ")
    for regex in _SECRET_RES:
        out = regex.sub("[redacted]", out)
    return out[:limit] + ("…" if len(out) > limit else "")


@dataclass
class StepRecord:
    skill: str
    mode: str
    started: float = field(default_factory=time.monotonic)
    duration_ms: int = 0
    success: bool = False
    tools_used: list[str] = field(default_factory=list)
    error: str | None = None
    validation: list[str] = field(default_factory=list)


@dataclass
class SkillRun:
    run_id: str
    session_id: str
    skills: list[str]
    selection: str  # explicit | auto | command
    reasons: dict[str, str]
    task_preview: str
    started_at: str
    status: str = "running"
    duration_ms: int = 0
    steps: list[StepRecord] = field(default_factory=list)
    permission_requests: list[str] = field(default_factory=list)
    _t0: float = field(default_factory=time.monotonic, repr=False)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("_t0", None)
        for step in data["steps"]:
            step.pop("started", None)
        return data


class SkillExecutionRecorder:
    def __init__(self, max_runs: int = 200, persist: bool = True) -> None:
        self._runs: deque[SkillRun] = deque(maxlen=max_runs)
        self._persist = persist

    # ------------------------------------------------------------------
    def start(
        self,
        session_id: str,
        skills: list[str],
        selection: str,
        reasons: dict[str, str],
        task: str,
    ) -> SkillRun:
        run = SkillRun(
            run_id=str(uuid.uuid4()),
            session_id=session_id,
            skills=list(skills),
            selection=selection,
            reasons=dict(reasons),
            task_preview=redact(task),
            started_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        self._runs.append(run)
        logger.info(
            "skill_activation run=%s skills=%s selection=%s reasons=%s",
            run.run_id,
            ",".join(skills),
            selection,
            reasons,
        )
        return run

    def step(self, run: SkillRun, skill: str, mode: str) -> StepRecord:
        record = StepRecord(skill=skill, mode=mode)
        run.steps.append(record)
        return record

    def end_step(
        self,
        step: StepRecord,
        *,
        success: bool,
        tools_used: list[str] | None = None,
        error: str | None = None,
        validation: list[str] | None = None,
    ) -> None:
        step.duration_ms = int((time.monotonic() - step.started) * 1000)
        step.success = success
        step.tools_used = list(tools_used or [])
        step.error = redact(error, 200) if error else None
        step.validation = list(validation or [])
        logger.info(
            "skill_step skill=%s mode=%s success=%s ms=%d tools=%s validation=%s",
            step.skill,
            step.mode,
            success,
            step.duration_ms,
            step.tools_used,
            step.validation or "ok",
        )
        try:
            from src.infra.metrics import amadeus_skill_duration_seconds

            amadeus_skill_duration_seconds.labels(skill=step.skill, mode=step.mode).observe(
                step.duration_ms / 1000
            )
        except Exception:
            pass

    async def finish(self, run: SkillRun, status: str) -> None:
        run.status = status
        run.duration_ms = int((time.monotonic() - run._t0) * 1000)
        logger.info("skill_run_end run=%s status=%s ms=%d", run.run_id, status, run.duration_ms)
        try:
            from src.infra.metrics import amadeus_skill_runs_total

            for skill in run.skills:
                amadeus_skill_runs_total.labels(skill=skill, status=status).inc()
        except Exception:
            pass
        if self._persist:
            await self._save(run)

    async def _save(self, run: SkillRun) -> None:
        try:
            from src.infra.persistence.database import get_session
            from src.infra.persistence.orm_models import SkillExecutionORM

            async with get_session() as session:
                session.add(
                    SkillExecutionORM(
                        run_id=run.run_id,
                        session_id=run.session_id[:128],
                        skills=",".join(run.skills)[:512],
                        status=run.status,
                        selection=run.selection,
                        duration_ms=run.duration_ms,
                        details=run.to_dict(),
                    )
                )
        except Exception as exc:  # DB optional: never fail a run on persistence
            logger.debug("skill run not persisted: %s", exc)

    # ------------------------------------------------------------------
    def recent(self, session_id: str | None = None, limit: int = 10) -> list[SkillRun]:
        runs = [r for r in self._runs if session_id is None or r.session_id == session_id]
        return list(reversed(runs))[:limit]

    def active(self, session_id: str | None = None) -> list[SkillRun]:
        return [
            r
            for r in self._runs
            if r.status == "running" and (session_id is None or r.session_id == session_id)
        ]
