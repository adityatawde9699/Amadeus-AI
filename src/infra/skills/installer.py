"""
Skill installer — fetch → quarantine → inspect → report → (approval) → install.

Nothing fetched is ever executed or imported. The flow:

1. **Parse source**: ``owner/repo[/path][@ref]`` (GitHub shorthand) or
   ``https://<host>/<owner>/<repo>[.git][/tree/<ref>/<path>]``. Only hosts in
   ``allowed_hosts`` are accepted, and only over https.
2. **Fetch** with the system ``git``, hardened: no hooks, no submodules, no
   credential helpers or prompts, no system/global config, symlinks checked
   out as plain files, a shallow partial clone, sparse checkout of the skill
   path only, and a timeout. The resolved commit SHA is recorded, so the
   install is pinned even when the ref is a branch.
3. **Quarantine**: the skill directory is copied (regular files only, exec bits
   cleared, size and count limits) to ``data/skills/quarantine/<id>/<name>``.
4. **Inspect**: spec validation, Amadeus sidecar validation, license detection,
   static security scan, requested capabilities, scripts and declared
   dependency installs.
5. **Report + policy**: trust tier x scan verdict decides whether approval is
   possible (``dangerous`` is never installable; ``caution`` from a
   non-trusted repo needs an explicit ``force``).
6. **Approve** (user command) moves it to ``data/skills/installed/<name>``
   and writes the lock entry (source, ref, commit, content hash, license,
   verdict). Nothing is granted here; enabling is a separate user step.
"""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import shutil
import stat
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from src.core.domain.skills import SkillSource, is_sensitive
from src.infra.skills.manifest import SKILL_FILE, content_hash, load_manifest
from src.infra.skills.scanner import MAX_FILES, MAX_TOTAL_BYTES, ScanReport, scan_skill_dir


_SHORTHAND_RE = re.compile(
    r"^(?P<owner>[A-Za-z0-9_.-]{1,100})/(?P<repo>[A-Za-z0-9_.-]{1,100})"
    r"(?:/(?P<path>[A-Za-z0-9_./-]{1,300}))?(?:@(?P<ref>[A-Za-z0-9_./-]{1,200}))?$"
)
_URL_RE = re.compile(
    r"^https://(?P<host>[A-Za-z0-9.-]+)/(?P<owner>[A-Za-z0-9_.-]{1,100})/"
    r"(?P<repo>[A-Za-z0-9_.-]{1,100}?)(?:\.git)?"
    r"(?:/tree/(?P<ref>[A-Za-z0-9_.-]{1,200})(?:/(?P<path>[A-Za-z0-9_./-]{1,300}))?)?"
    r"(?:@(?P<ref2>[A-Za-z0-9_./-]{1,200}))?/?$"
)
_REF_RE = re.compile(r"^(?!-)[A-Za-z0-9_./-]{1,200}$")

PERMISSIVE_LICENSES = {
    "mit",
    "apache-2.0",
    "apache 2.0",
    "bsd-2-clause",
    "bsd-3-clause",
    "isc",
    "0bsd",
    "cc0-1.0",
    "cc-by-4.0",
    "unlicense",
    "mpl-2.0",
    "zlib",
}
COPYLEFT_HINTS = ("gpl", "agpl", "lgpl", "cc-by-sa", "share-alike", "sharealike")
PENDING_TTL_SECONDS = 3600


class SkillInstallError(Exception):
    """Install could not proceed (bad source, fetch failure, policy block)."""


@dataclass(frozen=True)
class SkillSourceSpec:
    host: str
    owner: str
    repo: str
    path: str
    ref: str  # "HEAD" = default branch

    @property
    def repo_id(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def url(self) -> str:
        return f"https://{self.host}/{self.owner}/{self.repo}.git"

    def display(self) -> str:
        path = f"/{self.path}" if self.path else ""
        return f"{self.host}/{self.repo_id}{path}@{self.ref}"


def parse_source(spec: str, allowed_hosts: tuple[str, ...] = ("github.com",)) -> SkillSourceSpec:
    spec = spec.strip()
    host = "github.com"
    match = _SHORTHAND_RE.match(spec)
    if match and not spec.startswith(("http:", "https:")):
        groups = match.groupdict()
        ref = groups.get("ref") or "HEAD"
    else:
        match = _URL_RE.match(spec)
        if not match:
            raise SkillInstallError(
                "Source must look like owner/repo/path/to/skill@ref or an https URL"
            )
        groups = match.groupdict()
        host = groups["host"].lower()
        ref = groups.get("ref2") or groups.get("ref") or "HEAD"
    if host not in allowed_hosts:
        raise SkillInstallError(f"Host {host!r} is not in SKILLS_ALLOWED_HOSTS")
    path = (groups.get("path") or "").strip("/")
    if ".." in Path(path).parts:
        raise SkillInstallError("Path must not contain '..'")
    if not _REF_RE.match(ref) or ".." in ref:
        raise SkillInstallError("Invalid git ref")
    return SkillSourceSpec(host, groups["owner"], groups["repo"], path, ref)


def classify_license(declared: str | None, files: list[str], texts: list[str]) -> tuple[str, str]:
    """Return (license label, assessment: permissive | copyleft | unknown)."""
    candidates = [declared or "", *texts]
    blob = " ".join(c[:2000] for c in candidates).lower()
    label = (declared or "").strip()
    if not label:
        if "mit license" in blob or "permission is hereby granted, free of charge" in blob:
            label = "MIT"
        elif "apache license" in blob and "version 2.0" in blob:
            label = "Apache-2.0"
        elif "attribution-sharealike" in blob:
            label = "CC-BY-SA-4.0"
        elif "gnu general public license" in blob:
            label = "GPL"
        elif "bsd" in blob and "redistribution and use" in blob:
            label = "BSD"
        elif files:
            label = f"see {files[0]}"
        else:
            label = "none declared"
    norm = label.lower().replace(" license", "").strip()
    if any(h in blob or h in norm for h in COPYLEFT_HINTS):
        return label, "copyleft"
    if norm in PERMISSIVE_LICENSES or norm.split(".")[0] in {"mit", "bsd"} or norm == "bsd":
        return label, "permissive"
    if "proprietary" in blob or "all rights reserved" in blob:
        return label, "proprietary"
    return label, "unknown"


@dataclass
class InstallReport:
    staged_id: str
    name: str
    source: SkillSourceSpec
    commit: str
    trust: str  # trusted | community
    content_hash: str
    description: str = ""
    version: str = ""
    license: str = ""
    license_assessment: str = ""
    capabilities: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    scan: ScanReport = field(default_factory=ScanReport)
    decision: str = "allow"  # allow | force | block
    replaces_version: str | None = None
    created_at: float = 0.0

    @property
    def verdict(self) -> str:
        return self.scan.verdict

    def render(self) -> str:
        """Compact, human-readable security report (Telegram-safe plain text)."""
        icon = {"safe": "🟢", "caution": "🟡", "dangerous": "🔴"}[self.verdict]
        lines = [
            f"Skill security report: {self.name} {self.version}".strip(),
            f"Source: {self.source.display()}",
            f"Commit: {self.commit[:12]} ({self.trust} source)",
            f"License: {self.license} ({self.license_assessment})",
            f"Scan: {icon} {self.verdict} — {self.scan.files} files, "
            f"{self.scan.total_bytes // 1024} KiB",
        ]
        if self.replaces_version is not None:
            lines.append(f"Update: replaces installed version {self.replaces_version}")
        if self.description:
            lines.append(f"About: {self.description[:200]}")
        if self.capabilities:
            lines.append("Requests permissions:")
            for cap in self.capabilities:
                lines.append(f"  • {cap}{' ⚠️ sensitive' if is_sensitive(cap) else ''}")
        else:
            lines.append("Requests permissions: none (instructions only)")
        if self.scan.scripts:
            lines.append(
                f"Scripts ({len(self.scan.scripts)}, never run automatically): "
                + ", ".join(self.scan.scripts[:5])
            )
        if self.scan.dependency_files or self.scan.declared_installs:
            deps = self.scan.dependency_files + self.scan.declared_installs
            lines.append("Dependencies (not installed): " + "; ".join(deps[:5]))
        for problem in self.errors:
            lines.append(f"❌ {problem}")
        findings = self.scan.summary(limit=6)
        if findings:
            lines.append("Findings:")
            lines.extend(f"  {f}" for f in findings)
        lines.append(
            {
                "allow": "Decision: can be installed with your approval.",
                "force": "Decision: warnings found — approval requires 'force'.",
                "block": "Decision: BLOCKED — this skill cannot be installed.",
            }[self.decision]
        )
        return "\n".join(lines)


class SkillInstaller:
    def __init__(
        self,
        data_dir: Path,
        *,
        allowed_hosts: tuple[str, ...] = ("github.com",),
        trusted_repos: tuple[str, ...] = (),
        git_binary: str = "git",
        fetch_timeout: float = 120.0,
    ) -> None:
        self.installed_dir = data_dir / "installed"
        self.quarantine_dir = data_dir / "quarantine"
        self.allowed_hosts = tuple(h.lower() for h in allowed_hosts)
        self.trusted_repos = {r.lower() for r in trusted_repos}
        self.git_binary = git_binary
        self.fetch_timeout = fetch_timeout
        self._pending: dict[str, InstallReport] = {}

    # ------------------------------------------------------------------
    async def stage(
        self, spec: str, *, existing_version: str | None = None, expect_name: str | None = None
    ) -> InstallReport:
        source = parse_source(spec, self.allowed_hosts)
        self._expire_pending()
        staged_id = secrets.token_hex(4)
        workdir = Path(tempfile.mkdtemp(prefix="amadeus-skill-fetch-"))
        try:
            commit = await self._fetch(source, workdir / "repo")
            skill_src = self._locate_skill(workdir / "repo", source.path)
            name = skill_src.name
            if expect_name and name != expect_name:
                raise SkillInstallError(f"Source contains skill {name!r}, expected {expect_name!r}")
            quarantine = self.quarantine_dir / staged_id / name
            self._copy_tree(skill_src, quarantine)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        report = self.inspect(quarantine, source, commit, staged_id)
        report.replaces_version = existing_version
        self._pending[staged_id] = report
        return report

    def inspect(
        self, skill_dir: Path, source: SkillSourceSpec, commit: str, staged_id: str
    ) -> InstallReport:
        """Validate + scan a quarantined skill and decide the install policy."""
        import time

        result = load_manifest(skill_dir, SkillSource.COMMUNITY)
        scan = scan_skill_dir(skill_dir)
        trusted = source.repo_id.lower() in self.trusted_repos
        license_files = sorted(
            p.name
            for p in skill_dir.iterdir()
            if p.is_file() and p.name.upper().startswith(("LICENSE", "COPYING"))
        )
        texts = [
            (skill_dir / f).read_text(encoding="utf-8", errors="replace") for f in license_files
        ]
        manifest = result.manifest
        label, assessment = classify_license(
            manifest.license if manifest else None, license_files, texts
        )
        report = InstallReport(
            staged_id=staged_id,
            name=skill_dir.name,
            source=source,
            commit=commit,
            trust="trusted" if trusted else "community",
            content_hash=content_hash(skill_dir),
            description=manifest.description if manifest else "",
            version=manifest.version if manifest else "",
            license=label,
            license_assessment=assessment,
            capabilities=list(manifest.capabilities) if manifest else [],
            tools=list(manifest.tools) if manifest else [],
            errors=list(result.errors),
            warnings=list(result.warnings),
            scan=scan,
            created_at=time.monotonic(),
        )
        if report.errors or scan.verdict == "dangerous":
            report.decision = "block"
        elif (scan.verdict == "caution" and not trusted) or assessment in (
            "unknown",
            "proprietary",
            "copyleft",
        ):
            report.decision = "force"
        else:
            report.decision = "allow"
        return report

    def pending(self, staged_id: str) -> InstallReport | None:
        self._expire_pending()
        return self._pending.get(staged_id)

    def approve(self, staged_id: str, *, force: bool = False) -> tuple[InstallReport, Path]:
        """Move a staged skill into place. Returns (report, installed path).

        Re-hashes the quarantined copy so a modification between report and
        approval is detected.
        """
        report = self.pending(staged_id)
        if report is None:
            raise SkillInstallError("No pending install with that id (it may have expired)")
        if report.decision == "block":
            raise SkillInstallError("This skill is blocked by policy and cannot be installed")
        if report.decision == "force" and not force:
            raise SkillInstallError("This install has warnings; approve with 'force' to proceed")
        quarantine = self.quarantine_dir / staged_id / report.name
        if content_hash(quarantine) != report.content_hash:
            raise SkillInstallError("Quarantined files changed after the report; staging again")
        target = self.installed_dir / report.name
        self.installed_dir.mkdir(parents=True, exist_ok=True)
        backup = None
        if target.exists():
            backup = target.with_name(f".{report.name}.old-{staged_id}")
            target.rename(backup)
        try:
            shutil.move(str(quarantine), str(target))
        except Exception:
            if backup is not None:
                backup.rename(target)
            raise
        if backup is not None:
            shutil.rmtree(backup, ignore_errors=True)
        shutil.rmtree(self.quarantine_dir / staged_id, ignore_errors=True)
        self._pending.pop(staged_id, None)
        return report, target

    def reject(self, staged_id: str) -> bool:
        report = self._pending.pop(staged_id, None)
        shutil.rmtree(self.quarantine_dir / staged_id, ignore_errors=True)
        return report is not None

    def remove(self, name: str) -> bool:
        target = self.installed_dir / name
        if not target.is_dir() or target.is_symlink():
            return False
        if target.resolve().parent != self.installed_dir.resolve():
            return False
        shutil.rmtree(target)
        return True

    def lock_entry(self, report: InstallReport) -> dict[str, object]:
        return {
            "source": "community",
            "origin": {
                "host": report.source.host,
                "repo": report.source.repo_id,
                "path": report.source.path,
                "ref": report.source.ref,
                "commit": report.commit,
            },
            "version": report.version,
            "content_hash": report.content_hash,
            "license": report.license,
            "scan_verdict": report.verdict,
            "installed_at": datetime.now(UTC).isoformat(timespec="seconds"),
            # Installing ≠ enabling: the user enables (and grants) separately.
            "enabled": False,
            "approved": False,
            "granted": [],
        }

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _expire_pending(self) -> None:
        import time

        now = time.monotonic()
        for staged_id, report in list(self._pending.items()):
            if now - report.created_at > PENDING_TTL_SECONDS:
                self.reject(staged_id)

    def _git_env(self, home: Path) -> dict[str, str]:
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),  # no user ~/.gitconfig, no credential helpers
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": "https",
            "LC_ALL": "C",
        }

    async def _git(self, args: list[str], cwd: Path, env: dict[str, str]) -> str:
        hardening = [
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.symlinks=false",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "protocol.allow=never",
            "-c",
            "protocol.https.allow=always",
            "-c",
            "submodule.recurse=false",
            "-c",
            "credential.helper=",
            "-c",
            "http.followRedirects=false",
        ]
        proc = await asyncio.create_subprocess_exec(
            self.git_binary,
            *hardening,
            *args,
            cwd=str(cwd),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=self.fetch_timeout)
        except TimeoutError as exc:
            proc.kill()
            raise SkillInstallError("git fetch timed out") from exc
        if proc.returncode != 0:
            message = err.decode(errors="replace").strip().splitlines()[-1:] or ["failed"]
            raise SkillInstallError(f"git {args[0]} failed: {message[0][:200]}")
        return out.decode(errors="replace").strip()

    async def _fetch(self, source: SkillSourceSpec, dest: Path) -> str:
        dest.mkdir(parents=True)
        env = self._git_env(dest.parent)
        await self._git(["init", "-q"], dest, env)
        await self._git(["remote", "add", "origin", source.url], dest, env)
        await self._git(
            [
                "fetch",
                "-q",
                "--depth=1",
                "--no-tags",
                "--filter=blob:none",
                "--no-recurse-submodules",
                "origin",
                source.ref,
            ],
            dest,
            env,
        )
        if source.path:
            await self._git(["sparse-checkout", "set", "--no-cone", f"/{source.path}/"], dest, env)
        await self._git(["checkout", "-q", "--detach", "FETCH_HEAD"], dest, env)
        return await self._git(["rev-parse", "HEAD"], dest, env)

    @staticmethod
    def _locate_skill(repo: Path, path: str) -> Path:
        base = (repo / path) if path else repo
        if base.is_symlink() or not base.resolve().is_relative_to(repo.resolve()):
            raise SkillInstallError("Skill path escapes the repository")
        if (base / SKILL_FILE).is_file():
            return base
        candidates = [
            p.parent for p in base.rglob(SKILL_FILE) if ".git" not in p.parts and p.is_file()
        ]
        if len(candidates) == 1:
            return candidates[0]
        if not candidates:
            raise SkillInstallError("No SKILL.md found at that location")
        names = ", ".join(sorted(c.relative_to(repo).as_posix() for c in candidates)[:10])
        raise SkillInstallError(
            f"Several skills found; add the path, e.g. owner/repo/<path>. Found: {names}"
        )

    @staticmethod
    def _copy_tree(src: Path, dest: Path) -> None:
        """Copy regular files only; drop exec bits; enforce limits."""
        files = 0
        total = 0
        for path in sorted(src.rglob("*")):
            rel = path.relative_to(src)
            if ".git" in rel.parts:
                continue
            if path.is_symlink():
                # core.symlinks=false makes git write links as plain files, so
                # a real symlink here means something unexpected: refuse.
                raise SkillInstallError(f"Symbolic link in skill: {rel}")
            if path.is_dir():
                continue
            files += 1
            total += path.stat().st_size
            if files > MAX_FILES or total > MAX_TOTAL_BYTES:
                raise SkillInstallError("Skill exceeds the size/file-count limit")
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            target.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)
