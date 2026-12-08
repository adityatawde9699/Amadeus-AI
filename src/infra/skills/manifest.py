"""
Parse and validate a skill directory into a :class:`SkillManifest`.

Validation follows the agentskills.io specification
(https://agentskills.io/specification): ``name`` 1-64 chars of ``[a-z0-9-]``
without leading/trailing/double hyphens and equal to the directory name;
``description`` 1-1024 chars; ``compatibility`` ≤500 chars; ``metadata`` a map.

Deviations seen in real published skills (nested ``metadata`` maps, free-text
licenses, client-specific ``allowed-tools``) are *warnings*, not errors, so
reviewed third-party skills load unmodified.

Amadeus extensions are read from an optional ``amadeus.yaml`` sidecar.

Reading is bounded (file sizes, YAML aliases) and never executes anything:
YAML is parsed with ``safe_load``.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from src.core.domain.skills import (
    CAPABILITIES,
    OutputValidation,
    SkillManifest,
    SkillMode,
    SkillSource,
    SkillStage,
    WorkflowStep,
)


SKILL_FILE = "SKILL.md"
SIDECAR_FILE = "amadeus.yaml"

MAX_SKILL_MD_BYTES = 256 * 1024
MAX_SIDECAR_BYTES = 32 * 1024
MAX_NAME = 64
MAX_DESCRIPTION = 1024
MAX_COMPATIBILITY = 500
MAX_TRIGGERS = 16
MAX_EXAMPLES = 24
MIN_EXAMPLE_CHARS = 12
MAX_EXAMPLE_CHARS = 200
MIN_TRIGGER_CHARS = 6
MAX_WORKFLOW_STEPS = 12

_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_STEP_ID_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,96}$")
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_VERSION_RE = re.compile(r"^\d+(?:\.\d+){0,2}(?:[-+][0-9A-Za-z.-]+)?$")
_REQUIRES_RE = re.compile(r"^(>=|==|<=|>|<)?\s*(\d+(?:\.\d+){0,2})$")


class SkillParseError(ValueError):
    """The skill directory cannot be turned into a manifest."""


@dataclass
class ManifestResult:
    manifest: SkillManifest | None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    body: str = ""

    @property
    def ok(self) -> bool:
        return self.manifest is not None and not self.errors


# =============================================================================
# PUBLIC API
# =============================================================================


def validate_name(name: object) -> list[str]:
    """Spec rules for ``name`` (without the directory-match rule)."""
    if not isinstance(name, str) or not name:
        return ["frontmatter 'name' is required and must be a string"]
    errors = []
    if len(name) > MAX_NAME:
        errors.append(f"'name' exceeds {MAX_NAME} characters")
    if not _NAME_RE.match(name):
        errors.append(
            f"'name' {name!r} must use lowercase letters, digits and single hyphens, "
            "and must not start or end with a hyphen"
        )
    return errors


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Return (frontmatter mapping, body). Raises SkillParseError."""
    match = _FRONTMATTER_RE.match(text.lstrip("﻿"))
    if not match:
        raise SkillParseError("SKILL.md must start with a YAML frontmatter block ('---')")
    try:
        data = _safe_yaml(match.group(1))
    except yaml.YAMLError as exc:
        raise SkillParseError(f"invalid YAML frontmatter: {exc}") from exc
    if not isinstance(data, dict):
        raise SkillParseError("frontmatter must be a YAML mapping")
    return data, text[match.end() :].lstrip("\r\n")


def content_hash(skill_dir: Path, max_files: int = 2000) -> str:
    """SHA-256 over every regular file's relative path and bytes (sorted).

    Used to pin installed skills: a change on disk after installation is
    detected as tampering. Symlinks are hashed as their link text, never
    followed.
    """
    digest = hashlib.sha256()
    files = sorted(p for p in skill_dir.rglob("*") if p.is_file() or p.is_symlink())
    for count, path in enumerate(files):
        if count >= max_files:
            digest.update(b"<truncated>")
            break
        rel = path.relative_to(skill_dir).as_posix()
        digest.update(rel.encode())
        digest.update(b"\0")
        if path.is_symlink():
            digest.update(b"symlink:" + str(path.readlink()).encode())
        else:
            digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def load_manifest(
    skill_dir: Path,
    source: SkillSource,
    *,
    known_tools: set[str] | None = None,
    compute_hash: bool = True,
) -> ManifestResult:
    """Parse + validate one skill directory. Never raises for bad content."""
    result = ManifestResult(manifest=None)
    skill_md = skill_dir / SKILL_FILE

    if skill_dir.is_symlink() or not skill_dir.is_dir():
        result.errors.append("skill path must be a real directory (symlinks are not allowed)")
        return result
    if skill_md.is_symlink() or not skill_md.is_file():
        result.errors.append(f"missing {SKILL_FILE}")
        return result
    size = skill_md.stat().st_size
    if size > MAX_SKILL_MD_BYTES:
        result.errors.append(f"{SKILL_FILE} is {size} bytes (max {MAX_SKILL_MD_BYTES})")
        return result

    try:
        text = skill_md.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        result.errors.append(f"{SKILL_FILE} is not valid UTF-8")
        return result

    try:
        front, body = split_frontmatter(text)
    except SkillParseError as exc:
        result.errors.append(str(exc))
        return result

    result.body = body
    name = front.get("name")
    result.errors.extend(validate_name(name))
    if isinstance(name, str) and name != skill_dir.name:
        result.errors.append(f"'name' {name!r} must match the directory name {skill_dir.name!r}")

    description = front.get("description")
    if not isinstance(description, str) or not description.strip():
        result.errors.append("frontmatter 'description' is required and must be non-empty")
        description = ""
    elif len(description) > MAX_DESCRIPTION:
        result.errors.append(f"'description' exceeds {MAX_DESCRIPTION} characters")

    compatibility = front.get("compatibility")
    if compatibility is not None:
        if not isinstance(compatibility, str) or not compatibility.strip():
            result.errors.append("'compatibility' must be a non-empty string")
            compatibility = None
        elif len(compatibility) > MAX_COMPATIBILITY:
            result.errors.append(f"'compatibility' exceeds {MAX_COMPATIBILITY} characters")

    license_value = front.get("license")
    if license_value is not None and not isinstance(license_value, str):
        result.warnings.append("'license' should be a string")
        license_value = str(license_value)

    metadata = _string_metadata(front.get("metadata"), result.warnings)

    allowed_raw = front.get("allowed-tools")
    allowed_tools: tuple[str, ...] = ()
    if isinstance(allowed_raw, str):
        allowed_tools = tuple(allowed_raw.split())
    elif isinstance(allowed_raw, list):
        allowed_tools = tuple(str(x) for x in allowed_raw)
        result.warnings.append("'allowed-tools' should be a space-separated string")
    elif allowed_raw is not None:
        result.warnings.append("'allowed-tools' ignored: unsupported type")

    known = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
    for key in front:
        if key not in known:
            result.warnings.append(f"unknown frontmatter field {key!r} ignored")

    if body.count("\n") > 500:
        result.warnings.append("SKILL.md body exceeds the recommended 500 lines")

    sidecar, sidecar_errors, sidecar_warnings = _load_sidecar(skill_dir, known_tools)
    result.errors.extend(sidecar_errors)
    result.warnings.extend(sidecar_warnings)

    if result.errors:
        return result

    assert isinstance(name, str)
    version = sidecar.get("version") or metadata.get("version") or "0.0.0"

    result.manifest = SkillManifest(
        name=name,
        description=description.strip(),
        path=skill_dir,
        source=source,
        license=license_value,
        compatibility=compatibility,
        metadata=metadata,
        allowed_tools=allowed_tools,
        version=str(version),
        requires_amadeus=sidecar.get("requires_amadeus"),
        triggers=tuple(sidecar.get("triggers", ())),
        keywords=tuple(sidecar.get("keywords", ())),
        capabilities=tuple(sidecar.get("capabilities", ())),
        tools=tuple(sidecar.get("tools", ())),
        depends=tuple(sidecar.get("depends", ())),
        stage=sidecar.get("stage", SkillStage.GENERAL),
        mode=sidecar.get("mode", SkillMode.GUIDED),
        expert=sidecar.get("expert", "generalist"),
        max_iterations=sidecar.get("max_iterations", 4),
        workflow=tuple(sidecar.get("workflow", ())),
        output_template=sidecar.get("output_template"),
        validation=sidecar.get("validation", OutputValidation()),
        prompt_sections=tuple(sidecar.get("prompt_sections", ())),
        auto_activate=sidecar.get("auto_activate", True),
        require_tools=sidecar.get("require_tools", False),
        examples=tuple(sidecar.get("examples", ())),
        has_sidecar=bool(sidecar.get("_present")),
        content_hash=content_hash(skill_dir) if compute_hash else "",
        body_chars=len(body),
    )
    return result


def version_satisfies(requirement: str | None, current: str) -> bool:
    """Evaluate a simple ``>=6.0`` style requirement. None/empty → True."""
    if not requirement:
        return True
    match = _REQUIRES_RE.match(requirement.strip())
    if not match:
        return False
    op = match.group(1) or ">="
    want = _version_tuple(match.group(2))
    have = _version_tuple(current)
    return {
        ">=": have >= want,
        ">": have > want,
        "<=": have <= want,
        "<": have < want,
        "==": have == want,
    }[op]


# =============================================================================
# INTERNALS
# =============================================================================


class _NoAliasLoader(yaml.SafeLoader):
    """SafeLoader that rejects anchors/aliases (billion-laughs defence)."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            raise yaml.YAMLError("YAML aliases are not allowed in skill files")
        return super().compose_node(parent, index)


def _safe_yaml(text: str) -> Any:
    return yaml.load(text, Loader=_NoAliasLoader)  # noqa: S506 — SafeLoader subclass


def _version_tuple(text: str) -> tuple[int, ...]:
    parts = re.findall(r"\d+", text)[:3]
    nums = [int(p) for p in parts] + [0] * (3 - len(parts))
    return tuple(nums)


def _string_metadata(raw: Any, warnings: list[str]) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        warnings.append("'metadata' must be a mapping; ignored")
        return {}
    out: dict[str, str] = {}
    for key, value in raw.items():
        if isinstance(value, (dict, list)):
            warnings.append(f"metadata.{key} is not a string (spec allows string values only)")
            continue
        out[str(key)] = "" if value is None else str(value)
    return out


def _str_list(raw: Any, field_name: str, errors: list[str], limit: int = 64) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = raw.split()
    if not isinstance(raw, list) or not all(isinstance(x, (str, int, float)) for x in raw):
        errors.append(f"amadeus.yaml '{field_name}' must be a list of strings")
        return []
    if len(raw) > limit:
        errors.append(f"amadeus.yaml '{field_name}' has more than {limit} entries")
        return []
    return [str(x).strip() for x in raw if str(x).strip()]


def _load_sidecar(
    skill_dir: Path, known_tools: set[str] | None
) -> tuple[dict[str, Any], list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    path = skill_dir / SIDECAR_FILE
    if not path.exists():
        return {}, errors, warnings
    if path.is_symlink() or not path.is_file():
        return {}, [f"{SIDECAR_FILE} must be a regular file"], warnings
    if path.stat().st_size > MAX_SIDECAR_BYTES:
        return {}, [f"{SIDECAR_FILE} exceeds {MAX_SIDECAR_BYTES} bytes"], warnings
    try:
        raw = _safe_yaml(path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        return {}, [f"invalid {SIDECAR_FILE}: {exc}"], warnings
    if not isinstance(raw, dict):
        return {}, [f"{SIDECAR_FILE} must be a mapping"], warnings

    out: dict[str, Any] = {"_present": True}

    allowed_keys = {
        "version",
        "requires_amadeus",
        "triggers",
        "keywords",
        "capabilities",
        "tools",
        "depends",
        "stage",
        "mode",
        "expert",
        "max_iterations",
        "workflow",
        "output_template",
        "validation",
        "prompt_sections",
        "auto_activate",
        "require_tools",
        "examples",
        "upstream",
    }
    for key in raw:
        if key not in allowed_keys:
            warnings.append(f"amadeus.yaml: unknown key {key!r} ignored")

    if "version" in raw:
        version = str(raw["version"])
        if not _VERSION_RE.match(version):
            errors.append(f"amadeus.yaml 'version' {version!r} is not a semantic version")
        out["version"] = version

    if raw.get("requires_amadeus") is not None:
        req = str(raw["requires_amadeus"])
        if not _REQUIRES_RE.match(req.strip()):
            errors.append(f"amadeus.yaml 'requires_amadeus' {req!r} is not like '>=6.0'")
        out["requires_amadeus"] = req

    triggers = _str_list(raw.get("triggers"), "triggers", errors, limit=MAX_TRIGGERS)
    for trig in triggers:
        if len(trig) < MIN_TRIGGER_CHARS:
            errors.append(
                f"trigger {trig!r} is too short (min {MIN_TRIGGER_CHARS} chars) — "
                "short triggers hijack unrelated requests"
            )
    out["triggers"] = [t.lower() for t in triggers]
    out["keywords"] = [k.lower() for k in _str_list(raw.get("keywords"), "keywords", errors)]
    if isinstance(raw.get("examples"), str):
        errors.append("amadeus.yaml 'examples' must be a list of strings")
    examples = _str_list(raw.get("examples"), "examples", errors, limit=MAX_EXAMPLES)
    for example in examples:
        if not MIN_EXAMPLE_CHARS <= len(example) <= MAX_EXAMPLE_CHARS:
            errors.append(
                f"example {example[:40]!r} must be {MIN_EXAMPLE_CHARS}-{MAX_EXAMPLE_CHARS} chars"
            )
    out["examples"] = examples

    caps = _str_list(raw.get("capabilities"), "capabilities", errors, limit=len(CAPABILITIES))
    for cap in caps:
        if cap not in CAPABILITIES:
            errors.append(f"unknown capability {cap!r} (see CAPABILITIES)")
    out["capabilities"] = caps

    tools = _str_list(raw.get("tools"), "tools", errors)
    for tool in tools:
        if not _TOOL_NAME_RE.match(tool):
            errors.append(f"invalid tool name {tool!r}")
    if known_tools is not None:
        missing = [t for t in tools if t not in known_tools]
        if missing:
            warnings.append(f"tools not registered in this installation: {', '.join(missing)}")
    out["tools"] = tools

    depends = _str_list(raw.get("depends"), "depends", errors, limit=8)
    for dep in depends:
        errors.extend(f"depends: {e}" for e in validate_name(dep))
    if skill_dir.name in depends:
        errors.append("a skill cannot depend on itself")
    out["depends"] = depends

    if "stage" in raw:
        try:
            out["stage"] = SkillStage(str(raw["stage"]))
        except ValueError:
            errors.append(f"amadeus.yaml 'stage' must be one of {[s.value for s in SkillStage]}")

    if "mode" in raw:
        try:
            out["mode"] = SkillMode(str(raw["mode"]))
        except ValueError:
            errors.append(f"amadeus.yaml 'mode' must be one of {[m.value for m in SkillMode]}")

    if "expert" in raw:
        out["expert"] = str(raw["expert"])

    if "max_iterations" in raw:
        try:
            iters = int(raw["max_iterations"])
        except (TypeError, ValueError):
            iters = -1
        if not 1 <= iters <= 8:
            errors.append("amadeus.yaml 'max_iterations' must be an integer 1-8")
        else:
            out["max_iterations"] = iters

    if "auto_activate" in raw:
        out["auto_activate"] = bool(raw["auto_activate"])
    if "require_tools" in raw:
        out["require_tools"] = bool(raw["require_tools"])

    out["prompt_sections"] = _str_list(raw.get("prompt_sections"), "prompt_sections", errors)

    if raw.get("output_template") is not None:
        out["output_template"] = str(raw["output_template"])

    out["validation"] = _parse_validation(raw.get("validation"), errors)

    workflow = _parse_workflow(raw.get("workflow"), tools, errors)
    out["workflow"] = workflow
    if out.get("mode") == SkillMode.WORKFLOW and not workflow:
        errors.append("mode 'workflow' requires a non-empty 'workflow' list")
    if workflow and out.get("mode") != SkillMode.WORKFLOW:
        warnings.append("'workflow' is ignored unless mode is 'workflow'")

    return out, errors, warnings


def _parse_validation(raw: Any, errors: list[str]) -> OutputValidation:
    if raw is None:
        return OutputValidation()
    if not isinstance(raw, dict):
        errors.append("amadeus.yaml 'validation' must be a mapping")
        return OutputValidation()
    try:
        min_chars = int(raw.get("min_chars", 1))
        max_chars = raw.get("max_chars")
        max_chars = int(max_chars) if max_chars is not None else None
    except (TypeError, ValueError):
        errors.append("validation min_chars/max_chars must be integers")
        return OutputValidation()
    return OutputValidation(
        min_chars=max(0, min_chars),
        max_chars=max_chars,
        must_include=tuple(_str_list(raw.get("must_include"), "must_include", errors)),
        must_not_include=tuple(_str_list(raw.get("must_not_include"), "must_not_include", errors)),
    )


def _parse_workflow(raw: Any, tools: list[str], errors: list[str]) -> list[WorkflowStep]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        errors.append("amadeus.yaml 'workflow' must be a list")
        return []
    if len(raw) > MAX_WORKFLOW_STEPS:
        errors.append(f"workflow has more than {MAX_WORKFLOW_STEPS} steps")
        return []
    steps: list[WorkflowStep] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            errors.append(f"workflow step {index} must be a mapping")
            continue
        step_id = str(item.get("id", f"step{index + 1}"))
        if not _STEP_ID_RE.match(step_id) or step_id in seen:
            errors.append(f"workflow step id {step_id!r} is invalid or duplicated")
            continue
        seen.add(step_id)
        tool = item.get("tool")
        script = item.get("script")
        if bool(tool) == bool(script):
            errors.append(f"workflow step {step_id!r} needs exactly one of 'tool' or 'script'")
            continue
        if tool and str(tool) not in tools:
            errors.append(f"workflow step {step_id!r} uses tool {tool!r} not listed in 'tools'")
            continue
        if script:
            script = str(script)
            parts = Path(script).parts
            if not script.startswith("scripts/") or ".." in parts or Path(script).is_absolute():
                errors.append(f"workflow step {step_id!r}: script must be a path under scripts/")
                continue
            if not script.endswith(".py"):
                errors.append(f"workflow step {step_id!r}: only Python scripts are supported")
                continue
        args_raw = item.get("args") or {}
        if not isinstance(args_raw, dict):
            errors.append(f"workflow step {step_id!r}: 'args' must be a mapping")
            continue
        args = {str(k): str(v) for k, v in args_raw.items()}
        steps.append(
            WorkflowStep(
                id=step_id,
                tool=str(tool) if tool else None,
                args=args,
                script=script or None,
                optional=bool(item.get("optional", False)),
            )
        )
    return steps
