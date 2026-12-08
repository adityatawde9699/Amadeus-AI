"""
Skill Registry — discovery, lifecycle and dependency resolution.

Scans the configured skill roots, validates every skill, reconciles it with the
lock file (enabled flag, user grants, pinned content hash) and the live
ToolRegistry (are the declared tools present?), and exposes a catalog of
runnable skills.

Precedence on a name collision: builtin > vendored > organization > user >
community. The lower-precedence copy is reported and ignored, so an installed
skill can never shadow a built-in one.

Grant policy (see docs/architecture/skill_security.md):
* builtin / vendored skills (reviewed in this repository) get their requested
  *non-sensitive* capabilities by default;
* every other source starts NEEDS_REVIEW and gets nothing until the user
  enables it;
* sensitive capabilities are only ever granted by an explicit user command.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from src.app.services.skills.permissions import effective_tools
from src.core.domain.skills import (
    SkillManifest,
    SkillRecord,
    SkillSource,
    SkillStatus,
    is_sensitive,
)
from src.infra.skills.manifest import SKILL_FILE, load_manifest, version_satisfies
from src.infra.skills.scanner import scan_skill_dir


if TYPE_CHECKING:
    import builtins
    from pathlib import Path

    from src.app.services.tool_registry import ToolRegistry
    from src.infra.skills.state_store import SkillStateStore


logger = logging.getLogger(__name__)

MAX_DISCOVERY_DEPTH = 4


@dataclass(frozen=True)
class SkillRoot:
    path: Path
    source: SkillSource


@dataclass
class RegistryReport:
    loaded: list[str] = field(default_factory=list)
    invalid: dict[str, list[str]] = field(default_factory=dict)
    shadowed: list[str] = field(default_factory=list)
    warnings: dict[str, list[str]] = field(default_factory=dict)


class SkillDependencyError(ValueError):
    """Missing, disabled or cyclic skill dependency."""


class SkillRegistry:
    def __init__(
        self,
        roots: list[SkillRoot],
        state: SkillStateStore,
        tool_registry: ToolRegistry,
        amadeus_version: str = "6.0.0",
    ) -> None:
        self.roots = roots
        self.state = state
        self.tool_registry = tool_registry
        self.amadeus_version = amadeus_version
        self._records: dict[str, SkillRecord] = {}
        self._lock = threading.RLock()
        self.last_report = RegistryReport()

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------

    def refresh(self) -> RegistryReport:
        """(Re)scan every root. Cheap: reads frontmatter + sidecar only."""
        report = RegistryReport()
        manifests: dict[str, SkillManifest] = {}
        known_tools = set(self.tool_registry.list_names())

        for root in sorted(self.roots, key=lambda r: r.source.precedence):
            for skill_dir in self._find_skill_dirs(root.path):
                result = load_manifest(skill_dir, root.source, known_tools=known_tools)
                label = f"{root.source.value}:{skill_dir.name}"
                if result.warnings:
                    report.warnings[label] = list(result.warnings)
                if not result.ok or result.manifest is None:
                    report.invalid[label] = list(result.errors)
                    logger.warning("Skill %s invalid: %s", label, "; ".join(result.errors))
                    continue
                manifest = result.manifest
                if manifest.name in manifests:
                    winner = manifests[manifest.name].source.value
                    report.shadowed.append(f"{label} (shadowed by {winner})")
                    logger.warning("Skill name collision: %s ignored, %s copy wins", label, winner)
                    continue
                manifests[manifest.name] = manifest

        records = {name: self._build_record(m) for name, m in manifests.items()}
        with self._lock:
            self._records = records
        report.loaded = sorted(records)
        self.last_report = report
        logger.info(
            "Skill registry: %d loaded, %d invalid, %d shadowed",
            len(report.loaded),
            len(report.invalid),
            len(report.shadowed),
        )
        return report

    @staticmethod
    def _find_skill_dirs(root: Path) -> list[Path]:
        """Directories containing SKILL.md, up to MAX_DISCOVERY_DEPTH deep.

        Grouped layouts (``community/<group>/<skill>/SKILL.md``) are allowed;
        traversal stops below a directory that holds a SKILL.md. Symlinked
        directories are never followed.
        """
        found: list[Path] = []
        if not root.is_dir():
            return found

        def walk(directory: Path, depth: int) -> None:
            if depth > MAX_DISCOVERY_DEPTH:
                return
            try:
                children = sorted(directory.iterdir())
            except OSError:
                return
            for child in children:
                if child.is_symlink() or not child.is_dir() or child.name.startswith((".", "_")):
                    continue
                if (child / SKILL_FILE).is_file():
                    found.append(child)
                else:
                    walk(child, depth + 1)

        walk(root, 1)
        return found

    def _build_record(self, manifest: SkillManifest) -> SkillRecord:
        entry = self.state.get(manifest.name) or {}
        problems: list[str] = []
        scan_verdict: str | None = entry.get("scan_verdict")
        source = manifest.source

        # --- enabled / grants --------------------------------------------
        if source.reviewed_in_repo:
            enabled = bool(entry.get("enabled", True))
            if "granted" in entry:
                granted = set(self.state.granted(manifest.name))
            else:
                granted = {c for c in manifest.capabilities if not is_sensitive(c)}
            reviewed = True
        else:
            enabled = bool(entry.get("enabled", False))
            granted = set(self.state.granted(manifest.name))
            reviewed = bool(entry.get("approved", False))

        # Grants can never exceed what the skill requests.
        granted &= set(manifest.capabilities)

        # --- integrity (installed + user/org skills that were approved) --
        status: SkillStatus | None = None
        if not source.reviewed_in_repo:
            pinned = entry.get("content_hash")
            if pinned and pinned != manifest.content_hash:
                problems.append(
                    "files changed on disk since they were reviewed (content hash mismatch)"
                )
                status = SkillStatus.BLOCKED
        if not source.reviewed_in_repo and scan_verdict is None:
            scan_verdict = scan_skill_dir(manifest.path).verdict
        if scan_verdict == "dangerous" and not source.reviewed_in_repo:
            problems.append("security scan verdict: dangerous")
            status = SkillStatus.BLOCKED

        # --- compatibility -----------------------------------------------
        if not version_satisfies(manifest.requires_amadeus, self.amadeus_version):
            problems.append(
                f"requires Amadeus {manifest.requires_amadeus} (this is {self.amadeus_version})"
            )
            status = status or SkillStatus.UNAVAILABLE
        missing_tools = [t for t in manifest.tools if self.tool_registry.get(t) is None]
        if missing_tools:
            problems.append(f"tools not available here: {', '.join(missing_tools)}")
            if manifest.tools and len(missing_tools) == len(manifest.tools):
                status = status or SkillStatus.UNAVAILABLE
        if manifest.mode.value == "workflow":
            required = {s.tool for s in manifest.workflow if s.tool and not s.optional}
            if required & set(missing_tools):
                status = status or SkillStatus.UNAVAILABLE

        if status is None:
            if not reviewed:
                status = SkillStatus.NEEDS_REVIEW
            elif not enabled:
                status = SkillStatus.DISABLED
            elif set(manifest.capabilities) - granted:
                status = SkillStatus.NEEDS_PERMISSION
            else:
                status = SkillStatus.READY

        return SkillRecord(
            manifest=manifest,
            status=status,
            enabled=enabled and reviewed,
            granted=frozenset(granted),
            problems=tuple(problems),
            scan_verdict=scan_verdict,
            origin={k: str(v) for k, v in (entry.get("origin") or {}).items()},
        )

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def get(self, name: str) -> SkillRecord | None:
        with self._lock:
            return self._records.get(name)

    def list(self) -> list[SkillRecord]:
        with self._lock:
            return sorted(self._records.values(), key=lambda r: r.name)

    def catalog(self) -> builtins.list[SkillRecord]:
        """Enabled skills that can run (possibly pending a permission grant)."""
        return [r for r in self.list() if r.runnable]

    def tools_for(self, name: str) -> builtins.list[str]:
        record = self.get(name)
        if record is None:
            return []
        return effective_tools(record.manifest, record.granted, self.tool_registry)

    # ------------------------------------------------------------------
    # Lifecycle (called only by the user-facing command service)
    # ------------------------------------------------------------------

    def set_enabled(self, name: str, enabled: bool) -> SkillRecord:
        record = self._require(name)
        if enabled and record.status is SkillStatus.BLOCKED:
            raise ValueError(f"'{name}' is blocked: {'; '.join(record.problems)}")
        fields: dict[str, object] = {"enabled": enabled}
        if enabled and not record.manifest.source.reviewed_in_repo:
            # Enabling is the user's review: pin the content they approved and
            # grant the non-sensitive capabilities the skill requests.
            fields["approved"] = True
            fields["content_hash"] = record.manifest.content_hash
            fields["source"] = record.manifest.source.value
            current = self.state.granted(name)
            current |= {c for c in record.manifest.capabilities if not is_sensitive(c)}
            fields["granted"] = sorted(current & set(record.manifest.capabilities))
        self.state.update(name, **fields)
        return self._rebuild(name)

    def grant(self, name: str, capability: str) -> SkillRecord:
        record = self._require(name)
        if capability not in record.manifest.capabilities:
            raise ValueError(f"'{name}' does not request {capability!r}")
        granted = set(record.granted) | {capability}
        self.state.set_granted(name, granted)
        return self._rebuild(name)

    def revoke(self, name: str, capability: str) -> SkillRecord:
        record = self._require(name)
        granted = set(record.granted) - {capability}
        self.state.set_granted(name, granted)
        return self._rebuild(name)

    def _rebuild(self, name: str) -> SkillRecord:
        record = self._require(name)
        fresh = self._build_record(record.manifest)
        with self._lock:
            self._records[name] = fresh
        return fresh

    def _require(self, name: str) -> SkillRecord:
        record = self.get(name)
        if record is None:
            raise KeyError(name)
        return record

    # ------------------------------------------------------------------
    # Dependencies
    # ------------------------------------------------------------------

    def resolve(self, names: builtins.list[str]) -> builtins.list[str]:
        """Expand dependencies and return an execution order.

        Dependencies run before their dependents; independent skills are
        ordered by stage (gather → analyze → produce) then by request order.

        Security: a dependency is only pulled in if it is runnable *and* the
        depending skill is at least as trusted. A community skill therefore
        cannot chain into a built-in skill that holds sensitive grants.
        """
        ordered: list[str] = []
        state: dict[str, str] = {}  # name -> "visiting" | "done"
        request_index = {n: i for i, n in enumerate(names)}

        def visit(name: str, requester: SkillRecord | None) -> None:
            record = self.get(name)
            if record is None:
                raise SkillDependencyError(f"skill '{name}' is not installed")
            if not record.runnable:
                raise SkillDependencyError(f"skill '{name}' is {record.status.value}")
            if requester is not None:
                if record.manifest.source.precedence < requester.manifest.source.precedence and any(
                    is_sensitive(c) for c in record.granted
                ):
                    raise SkillDependencyError(
                        f"'{requester.name}' ({requester.manifest.source.value}) may not "
                        f"depend on '{name}', which holds sensitive permissions"
                    )
            mark = state.get(name)
            if mark == "done":
                return
            if mark == "visiting":
                raise SkillDependencyError(f"dependency cycle involving '{name}'")
            state[name] = "visiting"
            deps = sorted(
                record.manifest.depends,
                key=lambda d: (self._stage_order(d), request_index.get(d, 99)),
            )
            for dep in deps:
                visit(dep, record)
            state[name] = "done"
            ordered.append(name)

        roots = sorted(dict.fromkeys(names), key=lambda n: (self._stage_order(n), request_index[n]))
        for name in roots:
            visit(name, None)
        return ordered

    def _stage_order(self, name: str) -> int:
        record = self.get(name)
        return record.manifest.stage.order if record else 99
