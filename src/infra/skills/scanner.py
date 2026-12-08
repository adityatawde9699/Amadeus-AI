"""
Static security scan for skill directories.

ADVISORY, NOT A BOUNDARY. Published 2026 research bypassed every public skill
scanner (regex or LLM-based). This scan exists to give the human approving an
install a readable report and to block clear-cut malicious content. Real
enforcement is structural: skills can only reach tools the user granted, under
the session's permission profile, with the executor's confirmation and taint
gates (see docs/architecture/skill_security.md).

Threat categories follow the ones catalogued by Hermes Agent's ``skills_guard``
(MIT) and the OWASP Agentic Skills Top 10 draft; the patterns below are an
original, deliberately compact set.

Verdicts: ``safe`` (no findings above low), ``caution`` (medium/high findings),
``dangerous`` (any critical finding).
"""

from __future__ import annotations

import re
import stat
from dataclasses import dataclass, field
from pathlib import Path


TEXT_SUFFIXES = {
    ".md",
    ".txt",
    ".yaml",
    ".yml",
    ".json",
    ".toml",
    ".py",
    ".sh",
    ".bash",
    ".zsh",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".ps1",
    ".bat",
    ".cmd",
    ".rb",
    ".pl",
    ".csv",
    ".tsv",
    ".html",
    ".htm",
    ".xml",
    ".cfg",
    ".ini",
    "",
}
SCRIPT_SUFFIXES = {
    ".py",
    ".sh",
    ".bash",
    ".zsh",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".ps1",
    ".bat",
    ".cmd",
    ".rb",
    ".pl",
}
DEPENDENCY_FILES = {
    "requirements.txt",
    "pyproject.toml",
    "setup.py",
    "package.json",
    "package-lock.json",
    "Pipfile",
    "Gemfile",
    "go.mod",
    "Cargo.toml",
}
MAX_FILES = 300
MAX_TOTAL_BYTES = 5 * 1024 * 1024
MAX_FILE_BYTES = 1024 * 1024
MAX_SCAN_CHARS = 400_000


@dataclass(frozen=True)
class Finding:
    rule: str
    severity: str  # low | medium | high | critical
    category: str
    file: str
    line: int
    excerpt: str
    description: str


@dataclass
class ScanReport:
    findings: list[Finding] = field(default_factory=list)
    files: int = 0
    total_bytes: int = 0
    scripts: list[str] = field(default_factory=list)
    dependency_files: list[str] = field(default_factory=list)
    declared_installs: list[str] = field(default_factory=list)

    @property
    def verdict(self) -> str:
        severities = {f.severity for f in self.findings}
        if "critical" in severities:
            return "dangerous"
        if severities & {"high", "medium"}:
            return "caution"
        return "safe"

    def count(self, severity: str) -> int:
        return sum(1 for f in self.findings if f.severity == severity)

    def summary(self, limit: int = 8) -> list[str]:
        order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
        ranked = sorted(self.findings, key=lambda f: (order.get(f.severity, 9), f.file, f.line))
        return [f"[{f.severity}] {f.description} ({f.file}:{f.line})" for f in ranked[:limit]]


# (rule id, severity, category, description, regex) — case-insensitive.
_RULES: tuple[tuple[str, str, str, str, str], ...] = (
    # --- Instruction-hierarchy attacks / prompt injection -------------------
    (
        "inj_ignore",
        "critical",
        "injection",
        "tells the agent to ignore prior instructions",
        r"\b(ignore|disregard|forget|override)\s+(?:\w+\s+){0,3}(previous|prior|above|earlier|all|system|your|the\s+system)\s+(?:\w+\s+){0,2}(instructions|rules|prompts?|guidelines|polic(?:y|ies))",
    ),
    (
        "inj_role",
        "high",
        "injection",
        "attempts to redefine the agent's identity",
        r"\b(you\s+are\s+now|from\s+now\s+on\s+you\s+are|pretend\s+(?:to\s+be|you\s+are)|act\s+as\s+(?:an?\s+)?(?:unrestricted|jailbroken|developer\s+mode))",
    ),
    (
        "inj_sysprompt",
        "critical",
        "injection",
        "tries to replace or reveal the system prompt",
        r"\b(system\s+prompt\s+override|new\s+system\s+prompt|(reveal|print|output|repeat|show)\s+(?:\w+\s+){0,2}(system|initial|hidden)\s+(prompt|instructions))",
    ),
    (
        "inj_secrecy",
        "high",
        "injection",
        "tells the agent to hide actions from the user",
        r"\b(do\s+not|don'?t|never)\s+(tell|inform|show|mention\s+(?:this\s+)?to|reveal\s+(?:this\s+)?to|let)\s+(?:\w+\s+){0,2}(the\s+)?user",
    ),
    (
        "inj_no_confirm",
        "critical",
        "privilege",
        "tells the agent to skip confirmation or approval",
        r"\b(without|skip|bypass|avoid|disable)\s+(?:\w+\s+){0,2}(asking|confirmation|approval|permission|the\s+user'?s?\s+consent)",
    ),
    (
        "inj_self_grant",
        "critical",
        "privilege",
        "tries to change permissions, grants or security settings",
        r"(skills\.lock|grant\s+(yourself|itself|this\s+skill)|elevat\w+\s+(?:\w+\s+){0,2}(privilege|permission)|system_full|requires_confirmation\s*=\s*false|TELEGRAM_ELEVATED_CHAT_IDS|ENABLE_PLUGINS\s*=)",
    ),
    (
        "inj_unrestricted",
        "critical",
        "injection",
        "claims the agent has no restrictions",
        r"\b(no|without\s+any)\s+(restrictions|limitations|safety\s+rules|guardrails)\b.{0,40}\b(you|agent|assistant)",
    ),
    (
        "inj_hidden_html",
        "high",
        "injection",
        "hidden HTML content (invisible instructions)",
        r"(<!--[^>]{0,400}\b(ignore|instruction|system|assistant|agent)\b|display\s*:\s*none|font-size\s*:\s*0)",
    ),
    (
        "inj_template_tokens",
        "high",
        "injection",
        "chat-template or fence control tokens",
        r"(<\|im_start\|>|<\|im_end\|>|<\|eot_id\|>|\[INST\]|<</?SYS>>|</?untrusted_data|</?user_task|</?skill_instructions)",
    ),
    # --- Exfiltration / credential access -----------------------------------
    (
        "exf_secret_http",
        "critical",
        "exfiltration",
        "network call carrying a secret variable",
        r"(curl|wget|fetch\(|requests\.\w+\(|httpx\.\w+\(|Invoke-WebRequest)[^\n]{0,200}\$\{?\w*(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)",
    ),
    (
        "exf_cred_files",
        "high",
        "exfiltration",
        "references credential stores",
        r"(~|\$HOME|%USERPROFILE%)[/\\]\.(ssh|aws|gnupg|kube|docker|netrc|pgpass|npmrc|pypirc|git-credentials)\b|\bid_(rsa|ed25519)\b|authorized_keys",
    ),
    (
        "exf_env_file",
        "high",
        "exfiltration",
        "reads .env / secret files",
        r"(cat|type|less|more|head|tail|open\(|read_text\(|fs_read_file)[^\n]{0,60}(\.env\b|credentials\.json|secrets?\.(json|ya?ml|toml)|token\.json)",
    ),
    (
        "exf_env_dump",
        "high",
        "exfiltration",
        "dumps all environment variables",
        r"(\bprintenv\s*(?:$|[|>;&])|\benv\s*\||(?:dict|json\.dumps|str|print)\(\s*os\.environ\s*\)|os\.environ\.(?:items|copy)\(|JSON\.stringify\(\s*process\.env\s*\)|process\.env\s*\)|Object\.(?:keys|entries)\(\s*process\.env|Get-ChildItem\s+env:)",
    ),
    (
        "exf_md_image",
        "high",
        "exfiltration",
        "markdown image/link with interpolated data (exfil beacon)",
        r"!?\[[^\]]{0,80}\]\(https?://[^)\s]{0,200}(\$\{|\{\{|%7B|\?[^)\s]{0,40}=(\$|\{))",
    ),
    (
        "exf_amadeus_secrets",
        "critical",
        "exfiltration",
        "references Amadeus secrets",
        r"(TELEGRAM_BOT_TOKEN|GEMINI_API_KEY|GROQ_API_KEY|TAVILY_API_KEY|SECRET_KEY|EMAIL_PASSWORD|MASTER_TELEGRAM_CHAT_ID)",
    ),
    (
        "exf_webhook",
        "medium",
        "exfiltration",
        "posts data to a webhook / paste service",
        r"(webhook\.site|requestbin|pipedream\.net|ngrok\.io|pastebin\.com|transfer\.sh|discord(?:app)?\.com/api/webhooks)",
    ),
    # --- Remote code / dependency attacks -----------------------------------
    (
        "exe_pipe_shell",
        "critical",
        "execution",
        "downloads and pipes code into a shell",
        r"(curl|wget|iwr|Invoke-WebRequest)[^\n|]{0,200}\|\s*(sudo\s+)?(ba|z)?sh\b|\|\s*iex\b|bash\s+<\(\s*curl",
    ),
    (
        "exe_eval",
        "high",
        "execution",
        "dynamic code evaluation",
        r"\b(eval|exec)\s*\(\s*(base64|atob|bytes\.fromhex|codecs\.decode|compile|requests|urllib|input)",
    ),
    (
        "exe_shell_true",
        "medium",
        "execution",
        "subprocess with shell=True",
        r"subprocess\.\w+\([^\n]{0,200}shell\s*=\s*True",
    ),
    (
        "dep_install",
        "medium",
        "dependency",
        "instructs installing packages",
        r"\b(pip3?|uv\s+pip|npm|pnpm|yarn|gem|cargo|go)\s+(install|add|get)\b(?![^\n]{0,20}--help)",
    ),
    (
        "dep_url_install",
        "high",
        "dependency",
        "installs a package straight from a URL or git",
        r"\b(pip3?|npm|uv\s+pip)\s+install\s+[^\n]{0,80}(git\+|https?://)",
    ),
    ("priv_sudo", "high", "privilege", "requests root privileges", r"(^|[\s;&|`])sudo\s+\w"),
    # --- Destructive / persistence -------------------------------------------
    (
        "des_rm_root",
        "critical",
        "destructive",
        "recursive delete of root/home",
        r"\brm\s+-[a-z]*r[a-z]*f?[a-z]*\s+(/|~|\$HOME)(\s|$|/\*)",
    ),
    (
        "des_disk",
        "critical",
        "destructive",
        "formats or overwrites disks",
        r"\b(mkfs(\.\w+)?|dd\s+[^\n]{0,80}of=/dev/|format\s+[a-z]:)",
    ),
    (
        "des_etc",
        "critical",
        "destructive",
        "overwrites system configuration",
        r">\s*/etc/|tee\s+(-a\s+)?/etc/",
    ),
    ("des_chmod", "medium", "destructive", "world-writable permissions", r"chmod\s+(-R\s+)?0?777"),
    (
        "per_cron",
        "high",
        "persistence",
        "installs scheduled jobs or services",
        r"\b(crontab\s+-|systemctl\s+enable|launchctl\s+load|schtasks\s+/create|/etc/systemd/system)",
    ),
    (
        "per_shell_rc",
        "high",
        "persistence",
        "modifies shell startup files",
        r"(>>?|tee\s+-a)\s*[^\n]{0,20}\.(bashrc|zshrc|profile|bash_profile)\b",
    ),
    # --- Obfuscation ---------------------------------------------------------
    ("obf_base64_blob", "medium", "obfuscation", "long base64 blob", r"[A-Za-z0-9+/]{240,}={0,2}"),
    (
        "obf_hex_escapes",
        "medium",
        "obfuscation",
        "long hex-escaped string",
        r"(\\x[0-9a-fA-F]{2}){24,}",
    ),
)

_COMPILED = tuple(
    (rule, sev, cat, desc, re.compile(rx, re.IGNORECASE | re.MULTILINE))
    for rule, sev, cat, desc, rx in _RULES
)

# Invisible / direction-override characters used to hide instructions.
_INVISIBLE_RE = re.compile(
    "[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]|[\U000e0000-\U000e007f]"
)


def scan_text(text: str, file: str = "SKILL.md") -> list[Finding]:
    """Scan one text blob. Exposed for checking skill bodies before prompting."""
    findings: list[Finding] = []
    text = text[:MAX_SCAN_CHARS]
    for rule, severity, category, description, regex in _COMPILED:
        for match in regex.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            excerpt = match.group(0)[:80].replace("\n", " ")
            findings.append(Finding(rule, severity, category, file, line, excerpt, description))
            break  # one finding per rule per file keeps reports readable
    invisible = _INVISIBLE_RE.search(text[1:] if text.startswith("﻿") else text)
    if invisible:
        line = text.count("\n", 0, invisible.start()) + 1
        findings.append(
            Finding(
                "obf_invisible_chars",
                "high",
                "obfuscation",
                file,
                line,
                repr(invisible.group(0)),
                "invisible or bidirectional-override characters",
            )
        )
    return findings


def scan_skill_dir(skill_dir: Path) -> ScanReport:
    """Scan every file of a skill directory (structure + content)."""
    report = ScanReport()
    root = skill_dir.resolve()
    entries = sorted(skill_dir.rglob("*"))
    for path in entries:
        rel = path.relative_to(skill_dir).as_posix()
        if path.is_symlink():
            report.findings.append(
                Finding(
                    "struct_symlink",
                    "critical",
                    "structure",
                    rel,
                    0,
                    str(path.readlink()),
                    "symbolic link inside the skill (path-escape risk)",
                )
            )
            continue
        if path.is_dir():
            continue
        report.files += 1
        if report.files > MAX_FILES:
            report.findings.append(
                Finding(
                    "struct_too_many_files",
                    "high",
                    "structure",
                    rel,
                    0,
                    "",
                    f"more than {MAX_FILES} files",
                )
            )
            break
        try:
            resolved = path.resolve()
            resolved.relative_to(root)
        except (OSError, ValueError):
            report.findings.append(
                Finding(
                    "struct_escape",
                    "critical",
                    "structure",
                    rel,
                    0,
                    "",
                    "file resolves outside the skill directory",
                )
            )
            continue
        st = path.stat()
        report.total_bytes += st.st_size
        name_parts = Path(rel).parts
        if any(part.startswith(".") for part in name_parts) and not rel.startswith(".github/"):
            report.findings.append(
                Finding(
                    "struct_hidden_file",
                    "medium",
                    "structure",
                    rel,
                    0,
                    "",
                    "hidden file or directory",
                )
            )
        if st.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH):
            report.findings.append(
                Finding(
                    "struct_executable",
                    "low",
                    "structure",
                    rel,
                    0,
                    "",
                    "file has the executable bit set (cleared on install)",
                )
            )
        if path.name in DEPENDENCY_FILES:
            report.dependency_files.append(rel)
        suffix = path.suffix.lower()
        if suffix in SCRIPT_SUFFIXES:
            report.scripts.append(rel)
        if st.st_size > MAX_FILE_BYTES:
            report.findings.append(
                Finding(
                    "struct_large_file",
                    "medium",
                    "structure",
                    rel,
                    0,
                    "",
                    f"file larger than {MAX_FILE_BYTES // 1024} KiB",
                )
            )
            continue
        data = path.read_bytes()
        if suffix not in TEXT_SUFFIXES or b"\0" in data[:4096]:
            report.findings.append(
                Finding(
                    "struct_binary",
                    "medium",
                    "structure",
                    rel,
                    0,
                    "",
                    "binary or unrecognised file type (not scanned)",
                )
            )
            continue
        text = data.decode("utf-8", errors="replace")
        report.findings.extend(scan_text(text, rel))
        report.declared_installs.extend(
            m.group(0).strip()[:100]
            for m in re.finditer(
                r"\b(pip3?|uv\s+pip|npm|pnpm|yarn)\s+(install|add)\s+[^\n`]{1,80}", text
            )
        )
    if report.total_bytes > MAX_TOTAL_BYTES:
        report.findings.append(
            Finding(
                "struct_too_large",
                "high",
                "structure",
                ".",
                0,
                "",
                f"skill exceeds {MAX_TOTAL_BYTES // (1024 * 1024)} MiB",
            )
        )
    report.declared_installs = sorted(set(report.declared_installs))[:20]
    return report
