"""
``/skill`` command service — the only place where skill state changes.

Transport-agnostic: returns a :class:`CommandReply` with plain text and
optional buttons. Each button carries a short, single-use token that maps back
to a full command for the same session (Telegram's 64-byte ``callback_data``
cannot hold the command itself).

Authorisation
-------------
* Every user who reaches the command channel (Telegram allowlist) may list,
  inspect, search, run, enable and disable skills, and install with approval.
* Granting a *sensitive* capability needs ``SKILLS_SENSITIVE_GRANT_PROFILE``
  (default SYSTEM_FULL, i.e. ``TELEGRAM_ELEVATED_CHAT_IDS``).
* Destructive or trust-changing actions (enabling a non-reviewed skill,
  sensitive grants, installs, removals) always take a second, explicit
  confirmation step.
"""

from __future__ import annotations

import logging
import secrets
import shlex
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import yaml

from src.app.services.skills.permissions import describe_capability
from src.core.domain.models import PermissionProfile
from src.core.domain.skills import SkillSource, SkillStatus, is_sensitive
from src.infra.skills.installer import SkillInstallError


if TYPE_CHECKING:
    from pathlib import Path

    from src.app.services.skills.discovery import SkillMatcher
    from src.app.services.skills.observability import SkillExecutionRecorder
    from src.app.services.skills.registry import SkillRegistry
    from src.app.services.skills.runtime import SkillRuntime
    from src.core.domain.context import RequestContext
    from src.core.domain.skills import SkillRecord
    from src.infra.skills.installer import InstallReport, SkillInstaller


logger = logging.getLogger(__name__)

ACTION_TTL_SECONDS = 600
_STATUS_ICON = {
    SkillStatus.READY: "🟢",
    SkillStatus.NEEDS_PERMISSION: "🟡",
    SkillStatus.DISABLED: "⚪",
    SkillStatus.NEEDS_REVIEW: "🔵",
    SkillStatus.UNAVAILABLE: "⚫",
    SkillStatus.BLOCKED: "🔴",
    SkillStatus.INVALID: "🔴",
}

HELP = """Skills — reusable how-to procedures Amadeus can apply.

/skill list — installed skills and their status
/skill info <name> — details, permissions, source
/skill search <words> — find installed or known skills
/skill run <name> <task> — run a skill now
/skill enable <name> | disable <name>
/skill grant <name> <permission> | revoke <name> <permission>
/skill install <owner/repo/path@ref> — fetch, scan, then ask you
/skill update <name> | remove <name>
/skill history — your recent skill runs
/skill status — skills running now

You can also just say "use the <name> skill to …"."""


@dataclass
class CommandReply:
    text: str
    buttons: list[list[tuple[str, str]]] = field(default_factory=list)  # (label, token)


@dataclass
class _PendingAction:
    session_id: str
    command: str
    expires: float


class SkillCommandService:
    def __init__(
        self,
        registry: SkillRegistry,
        matcher: SkillMatcher,
        runtime: SkillRuntime,
        installer: SkillInstaller | None,
        recorder: SkillExecutionRecorder,
        *,
        catalog_path: Path | None = None,
        sensitive_grant_profile: PermissionProfile = PermissionProfile.SYSTEM_FULL,
    ) -> None:
        self.registry = registry
        self.matcher = matcher
        self.runtime = runtime
        self.installer = installer
        self.recorder = recorder
        self.catalog_path = catalog_path
        self.sensitive_grant_profile = sensitive_grant_profile
        self._actions: dict[str, _PendingAction] = {}

    # ------------------------------------------------------------------
    # Button tokens
    # ------------------------------------------------------------------

    def _action(self, session_id: str, command: str) -> str:
        now = time.monotonic()
        for token, action in list(self._actions.items()):
            if action.expires < now:
                self._actions.pop(token, None)
        token = secrets.token_urlsafe(6)
        self._actions[token] = _PendingAction(session_id, command, now + ACTION_TTL_SECONDS)
        return token

    def resolve_action(self, token: str, session_id: str) -> str | None:
        """Single-use: the token's command, only for the session that got it."""
        action = self._actions.get(token)
        if action is None or action.expires < time.monotonic():
            self._actions.pop(token, None)
            return None
        if action.session_id != session_id:
            logger.warning("skill action token used from another session — ignored")
            return None
        self._actions.pop(token, None)
        return action.command

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------

    async def handle(self, argument: str, context: RequestContext) -> CommandReply:
        try:
            parts = shlex.split(argument)
        except ValueError:
            parts = argument.split()
        if not parts:
            return CommandReply(HELP)
        verb, args = parts[0].lower(), parts[1:]
        handler = {
            "help": self._help,
            "list": self._list,
            "ls": self._list,
            "info": self._info,
            "show": self._info,
            "search": self._search,
            "find": self._search,
            "enable": self._enable,
            "disable": self._disable,
            "grant": self._grant,
            "revoke": self._revoke,
            "install": self._install,
            "approve": self._approve,
            "reject": self._reject,
            "update": self._update,
            "remove": self._remove,
            "uninstall": self._remove,
            "run": self._run,
            "history": self._history,
            "status": self._status,
            "reload": self._reload,
        }.get(verb)
        if handler is None:
            return CommandReply(f"Unknown skill command '{verb}'.\n\n{HELP}")
        try:
            return await handler(args, context)
        except KeyError as exc:
            return CommandReply(f"No skill named {exc.args[0]!r}. Try /skill list.")
        except (ValueError, SkillInstallError) as exc:
            return CommandReply(f"⚠️ {exc}")

    # ------------------------------------------------------------------
    # Read-only commands
    # ------------------------------------------------------------------

    async def _help(self, args: list[str], context: RequestContext) -> CommandReply:
        return CommandReply(HELP)

    async def _list(self, args: list[str], context: RequestContext) -> CommandReply:
        records = self.registry.list()
        if not records:
            return CommandReply("No skills installed.")
        groups: dict[str, list[str]] = {}
        for record in records:
            icon = _STATUS_ICON.get(record.status, "")
            groups.setdefault(record.manifest.source.value, []).append(
                f"{icon} {record.name} — {record.status.value.replace('_', ' ')}"
            )
        lines = [f"Skills ({len(records)}):"]
        for source in SkillSource:
            if source.value in groups:
                lines.append(f"\n{source.value.title()}:")
                lines.extend(groups[source.value])
        lines.append(
            "\n🟢 ready 🟡 needs permission 🔵 needs review ⚪ disabled ⚫ unavailable 🔴 blocked"
        )
        return CommandReply("\n".join(lines))

    async def _info(self, args: list[str], context: RequestContext) -> CommandReply:
        record = self._get(args)
        m = record.manifest
        lines = [
            f"{m.name} {m.version} — {_STATUS_ICON.get(record.status, '')} "
            f"{record.status.value.replace('_', ' ')}",
            m.description,
            f"Source: {m.source.value}"
            + (
                f" ({record.origin.get('repo')}@{record.origin.get('commit', '')[:12]})"
                if record.origin
                else ""
            ),
            f"Mode: {m.mode.value}; stage: {m.stage.value}",
        ]
        if m.license:
            lines.append(f"License: {m.license}")
        if m.capabilities:
            lines.append("Permissions:")
            for cap in m.capabilities:
                mark = "✅" if cap in record.granted else "⬜"
                lines.append(f"  {mark} {describe_capability(cap)}")
        tools = self.registry.tools_for(m.name)
        lines.append(f"Tools it can use now: {', '.join(tools) if tools else 'none'}")
        if m.depends:
            lines.append(f"Depends on: {', '.join(m.depends)}")
        if m.triggers and m.auto_activate:
            lines.append(f"Activates on: {', '.join(repr(t) for t in m.triggers[:5])}")
        for problem in record.problems:
            lines.append(f"⚠️ {problem}")
        buttons: list[list[tuple[str, str]]] = []
        session = context.session_id
        if record.status is SkillStatus.DISABLED or record.status is SkillStatus.NEEDS_REVIEW:
            buttons.append([("Enable", self._action(session, f"enable {m.name}"))])
        elif record.enabled:
            buttons.append([("Disable", self._action(session, f"disable {m.name}"))])
        return CommandReply("\n".join(lines), buttons)

    async def _search(self, args: list[str], context: RequestContext) -> CommandReply:
        query = " ".join(args).strip()
        if not query:
            return CommandReply("Usage: /skill search <words>")
        lines: list[str] = []
        found = self.matcher.search(query)
        if found:
            lines.append("Installed:")
            for record, _ in found:
                lines.append(
                    f"{_STATUS_ICON.get(record.status, '')} {record.name} — "
                    f"{record.manifest.description[:90]}"
                )
        known = self._catalog_matches(query)
        if known:
            lines.append("\nAvailable to install (reviewed sources):")
            for entry in known:
                lines.append(
                    f"• {entry['name']} — {entry.get('description', '')[:90]}\n"
                    f"  /skill install {entry['source']}  ({entry.get('license', '?')})"
                )
        return CommandReply("\n".join(lines) if lines else f"No skills match '{query}'.")

    def _catalog_matches(self, query: str) -> list[dict[str, Any]]:
        if self.catalog_path is None or not self.catalog_path.is_file():
            return []
        try:
            data = yaml.safe_load(self.catalog_path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return []
        from src.app.services.skills.discovery import tokenize

        words = set(tokenize(query))
        out = []
        for entry in data.get("skills", []):
            if not isinstance(entry, dict) or self.registry.get(str(entry.get("name"))):
                continue
            hay = set(
                tokenize(
                    f"{entry.get('name', '')} {entry.get('description', '')} "
                    f"{' '.join(entry.get('tags', []))}"
                )
            )
            if words & hay:
                out.append(entry)
        return out[:6]

    async def _history(self, args: list[str], context: RequestContext) -> CommandReply:
        limit = int(args[0]) if args and args[0].isdigit() else 8
        runs = self.recorder.recent(context.session_id, limit=min(limit, 25))
        if not runs:
            return CommandReply("No skill runs yet in this chat.")
        icon = {
            "success": "✅",
            "failed": "⚠️",
            "permission_required": "🔐",
            "validation_failed": "🟡",
            "unavailable": "⚫",
            "running": "⏳",
        }
        lines = ["Recent skill runs:"]
        for run in runs:
            tools = sorted({t for s in run.steps for t in s.tools_used})
            lines.append(
                f"{icon.get(run.status, '•')} {run.started_at[11:16]} "
                f"{' → '.join(run.skills)} — {run.status.replace('_', ' ')}, "
                f"{run.duration_ms / 1000:.1f}s"
                + (f", tools: {', '.join(tools[:4])}" if tools else "")
            )
        return CommandReply("\n".join(lines))

    async def _status(self, args: list[str], context: RequestContext) -> CommandReply:
        active = self.recorder.active(context.session_id)
        if not active:
            return CommandReply("No skills are running right now.")
        lines = ["Running:"]
        for run in active:
            done = len([s for s in run.steps if s.duration_ms])
            lines.append(f"⏳ {' → '.join(run.skills)} — step {done + 1}/{len(run.skills)}")
        return CommandReply("\n".join(lines))

    async def _reload(self, args: list[str], context: RequestContext) -> CommandReply:
        report = self.registry.refresh()
        text = f"Reloaded: {len(report.loaded)} skill(s)."
        if report.invalid:
            text += "\nInvalid: " + "; ".join(
                f"{k} ({v[0]})" for k, v in list(report.invalid.items())[:5]
            )
        return CommandReply(text)

    # ------------------------------------------------------------------
    # State-changing commands
    # ------------------------------------------------------------------

    async def _enable(self, args: list[str], context: RequestContext) -> CommandReply:
        record = self._get(args)
        confirmed = "confirm" in args[1:]
        if record.status is SkillStatus.BLOCKED:
            return CommandReply(f"🔴 {record.name} is blocked: {'; '.join(record.problems)}")
        if not record.manifest.source.reviewed_in_repo and not confirmed:
            caps = record.manifest.capabilities
            lines = [
                f"Enable '{record.name}' ({record.manifest.source.value} skill)?",
                f"Security scan: {record.scan_verdict or 'n/a'}",
                "It will be granted:",
            ]
            safe = [c for c in caps if not is_sensitive(c)]
            sensitive = [c for c in caps if is_sensitive(c)]
            lines.extend(f"  • {describe_capability(c)}" for c in safe) if safe else lines.append(
                "  (nothing)"
            )
            if sensitive:
                lines.append("Not granted (ask separately with /skill grant):")
                lines.extend(f"  • {describe_capability(c)}" for c in sensitive)
            token = self._action(context.session_id, f"enable {record.name} confirm")
            no = self._action(context.session_id, "help")
            return CommandReply("\n".join(lines), [[("✅ Enable", token), ("❌ Cancel", no)]])
        record = self.registry.set_enabled(record.name, True)
        text = f"✅ {record.name} enabled ({record.status.value.replace('_', ' ')})."
        if record.missing_grants:
            text += "\nStill needs: " + ", ".join(record.missing_grants)
        return CommandReply(text)

    async def _disable(self, args: list[str], context: RequestContext) -> CommandReply:
        record = self.registry.set_enabled(self._get(args).name, False)
        return CommandReply(f"⚪ {record.name} disabled.")

    async def _grant(self, args: list[str], context: RequestContext) -> CommandReply:
        if len(args) < 2:
            return CommandReply("Usage: /skill grant <skill> <permission>")
        record = self._get(args)
        capability = args[1]
        if capability not in record.manifest.capabilities:
            return CommandReply(
                f"{record.name} doesn't request {capability!r}. "
                f"It requests: {', '.join(record.manifest.capabilities) or 'nothing'}."
            )
        if not record.enabled:
            return CommandReply(f"Enable {record.name} first: /skill enable {record.name}")
        if is_sensitive(capability):
            if not context.permissions.satisfies(self.sensitive_grant_profile):
                return CommandReply(
                    f"🔐 Granting {capability} needs an elevated account "
                    f"({self.sensitive_grant_profile.value})."
                )
            if "confirm" not in args[2:]:
                token = self._action(
                    context.session_id, f"grant {record.name} {capability} confirm"
                )
                no = self._action(context.session_id, "help")
                return CommandReply(
                    f"⚠️ Allow '{record.name}' to use {describe_capability(capability)}?\n"
                    "Individual actions may still ask you to confirm.",
                    [[("✅ Allow", token), ("❌ Cancel", no)]],
                )
        record = self.registry.grant(record.name, capability)
        logger.info(
            "skill_grant skill=%s capability=%s session=%s",
            record.name,
            capability,
            context.session_id,
        )
        return CommandReply(f"✅ {record.name} may now use {capability}.")

    async def _revoke(self, args: list[str], context: RequestContext) -> CommandReply:
        if len(args) < 2:
            return CommandReply("Usage: /skill revoke <skill> <permission>")
        record = self.registry.revoke(self._get(args).name, args[1])
        return CommandReply(f"Revoked {args[1]} from {record.name}.")

    async def _install(self, args: list[str], context: RequestContext) -> CommandReply:
        if self.installer is None:
            return CommandReply("Skill installation is disabled (SKILLS_ALLOW_INSTALL=false).")
        if not args:
            return CommandReply("Usage: /skill install owner/repo/path/to/skill@ref")
        report = await self.installer.stage(args[0])
        existing = self.registry.get(report.name)
        if existing is not None and existing.manifest.source is not SkillSource.COMMUNITY:
            self.installer.reject(report.staged_id)
            return CommandReply(
                f"A {existing.manifest.source.value} skill named '{report.name}' already exists; "
                "an installed skill cannot replace it."
            )
        return self._report_reply(report, context)

    def _report_reply(self, report: InstallReport, context: RequestContext) -> CommandReply:
        text = report.render()
        buttons: list[list[tuple[str, str]]] = []
        if report.decision == "allow":
            buttons.append(
                [
                    ("✅ Install", self._action(context.session_id, f"approve {report.staged_id}")),
                    ("❌ Reject", self._action(context.session_id, f"reject {report.staged_id}")),
                ]
            )
        elif report.decision == "force":
            text += f"\nTo install anyway: /skill approve {report.staged_id} force"
            buttons.append(
                [("❌ Reject", self._action(context.session_id, f"reject {report.staged_id}"))]
            )
        else:
            self.installer.reject(report.staged_id) if self.installer else None
        return CommandReply(text, buttons)

    async def _approve(self, args: list[str], context: RequestContext) -> CommandReply:
        if self.installer is None or not args:
            return CommandReply("Usage: /skill approve <id> [force]")
        report, _path = self.installer.approve(args[0], force="force" in args[1:])
        entry = self.installer.lock_entry(report)
        self.registry.state.update(report.name, **entry)
        self.registry.refresh()
        logger.info(
            "skill_installed name=%s repo=%s commit=%s verdict=%s session=%s",
            report.name,
            report.source.repo_id,
            report.commit,
            report.verdict,
            context.session_id,
        )
        token = self._action(context.session_id, f"enable {report.name}")
        return CommandReply(
            f"📦 Installed {report.name} at {report.commit[:12]}. It is disabled until you "
            f"enable it.",
            [[("Review & enable", token)]],
        )

    async def _reject(self, args: list[str], context: RequestContext) -> CommandReply:
        if self.installer is None or not args:
            return CommandReply("Usage: /skill reject <id>")
        return CommandReply(
            "Install discarded."
            if self.installer.reject(args[0])
            else "Nothing pending with that id."
        )

    async def _update(self, args: list[str], context: RequestContext) -> CommandReply:
        if self.installer is None:
            return CommandReply("Skill installation is disabled.")
        record = self._get(args)
        if record.manifest.source is not SkillSource.COMMUNITY or not record.origin:
            return CommandReply(f"{record.name} was not installed from a repository.")
        origin = record.origin
        spec = f"{origin['repo']}"
        if origin.get("path"):
            spec += f"/{origin['path']}"
        spec += f"@{args[1] if len(args) > 1 else origin.get('ref', 'HEAD')}"
        report = await self.installer.stage(
            spec, existing_version=record.manifest.version, expect_name=record.name
        )
        if report.commit == origin.get("commit"):
            self.installer.reject(report.staged_id)
            return CommandReply(f"{record.name} is up to date ({report.commit[:12]}).")
        reply = self._report_reply(report, context)
        reply.text += (
            "\nUpdating re-pins the skill; it stays disabled until you re-enable it, and "
            "existing grants are reset."
        )
        return reply

    async def _remove(self, args: list[str], context: RequestContext) -> CommandReply:
        record = self._get(args)
        if record.manifest.source is not SkillSource.COMMUNITY:
            return CommandReply(
                f"{record.name} is a {record.manifest.source.value} skill; use /skill disable."
            )
        if "confirm" not in args[1:]:
            token = self._action(context.session_id, f"remove {record.name} confirm")
            return CommandReply(f"Remove {record.name}?", [[("🗑 Remove", token)]])
        if self.installer is not None:
            self.installer.remove(record.name)
        self.registry.state.remove(record.name)
        self.registry.refresh()
        return CommandReply(f"🗑 Removed {record.name}.")

    async def _run(self, args: list[str], context: RequestContext) -> CommandReply:
        if len(args) < 2:
            return CommandReply("Usage: /skill run <name>[,<name2>] <task>")
        names = [n.strip() for n in args[0].split(",") if n.strip()]
        for name in names:
            self._get([name])
        outcome = await self.runtime.run(names, " ".join(args[1:]), context, selection="command")
        buttons: list[list[tuple[str, str]]] = []
        for skill, cap in outcome.permission_requests[:3]:
            buttons.append(
                [
                    (
                        f"Grant {cap} to {skill}",
                        self._action(context.session_id, f"grant {skill} {cap}"),
                    )
                ]
            )
        return CommandReply(outcome.text, buttons)

    # ------------------------------------------------------------------
    def _get(self, args: list[str]) -> SkillRecord:
        if not args:
            raise ValueError("Which skill? e.g. /skill info web-research")
        record = self.registry.get(args[0].lower())
        if record is None:
            raise KeyError(args[0])
        return record
