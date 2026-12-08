"""SKILL.md / amadeus.yaml parsing and validation (agentskills.io rules)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from src.core.domain.skills import SkillMode, SkillSource, SkillStage
from src.infra.skills.manifest import (
    content_hash,
    load_manifest,
    validate_name,
    version_satisfies,
)
from tests.skills.conftest import write_skill


if TYPE_CHECKING:
    from pathlib import Path


def _load(path: Path, source: SkillSource = SkillSource.BUILTIN, **kw):  # type: ignore[no-untyped-def]
    return load_manifest(path, source, **kw)


def test_minimal_skill_parses(tmp_path: Path) -> None:
    result = _load(write_skill(tmp_path, "pdf-processing", "Extract PDF text. Use for PDFs."))
    assert result.ok, result.errors
    m = result.manifest
    assert m is not None
    assert m.name == "pdf-processing"
    assert m.mode is SkillMode.GUIDED
    assert m.capabilities == () and m.tools == ()
    assert m.content_hash and m.body_chars > 0
    assert m.catalog_line().startswith("- pdf-processing: Extract PDF text")


@pytest.mark.parametrize(
    "name",
    ["PDF-Processing", "-pdf", "pdf-", "pdf--processing", "a" * 65, "pdf_processing", ""],
)
def test_invalid_names(name: str) -> None:
    assert validate_name(name)


def test_name_must_match_directory(tmp_path: Path) -> None:
    skill = write_skill(tmp_path, "right-name")
    text = (skill / "SKILL.md").read_text().replace("name: right-name", "name: other-name")
    (skill / "SKILL.md").write_text(text)
    result = _load(skill)
    assert not result.ok
    assert any("must match the directory" in e for e in result.errors)


def test_description_required_and_bounded(tmp_path: Path) -> None:
    assert not _load(write_skill(tmp_path / "a", "s1", description="")).ok
    long = _load(write_skill(tmp_path / "b", "s2", description="x" * 1025))
    assert any("1024" in e for e in long.errors)


def test_compatibility_bounded(tmp_path: Path) -> None:
    result = _load(write_skill(tmp_path, "s3", frontmatter_extra=f"compatibility: {'y' * 501}\n"))
    assert any("compatibility" in e for e in result.errors)


def test_missing_frontmatter(tmp_path: Path) -> None:
    skill = tmp_path / "plain"
    skill.mkdir()
    (skill / "SKILL.md").write_text("# no frontmatter")
    assert any("frontmatter" in e for e in _load(skill).errors)


def test_yaml_aliases_rejected(tmp_path: Path) -> None:
    skill = tmp_path / "alias"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: alias\ndescription: &d boom\nlicense: *d\n---\nbody"
    )
    assert any("alias" in e.lower() for e in _load(skill).errors)


def test_real_world_deviations_are_warnings(tmp_path: Path) -> None:
    """K-Dense style nested metadata and Claude-specific allowed-tools still load."""
    extra = (
        "license: MIT license\nallowed-tools: Read Write Bash\n"
        "metadata:\n  version: '1.5'\n  openclaw:\n    primaryEnv: KEY\n"
    )
    result = _load(write_skill(tmp_path, "kdense-like", frontmatter_extra=extra))
    assert result.ok, result.errors
    assert result.manifest is not None
    assert result.manifest.allowed_tools == ("Read", "Write", "Bash")
    assert result.manifest.metadata == {"version": "1.5"}
    assert result.manifest.version == "1.5"
    assert any("metadata.openclaw" in w for w in result.warnings)


def test_sidecar_fields(tmp_path: Path) -> None:
    sidecar = {
        "version": "2.1.0",
        "stage": "gather",
        "capabilities": ["web.search"],
        "tools": ["web_search"],
        "triggers": ["Find Sources"],
        "depends": ["report-writing"],
        "max_iterations": 3,
        "validation": {"min_chars": 10, "must_include": ["http"]},
    }
    result = _load(write_skill(tmp_path, "researcher", sidecar=sidecar))
    assert result.ok, result.errors
    m = result.manifest
    assert m is not None and m.has_sidecar
    assert m.version == "2.1.0" and m.stage is SkillStage.GATHER
    assert m.triggers == ("find sources",)  # lower-cased
    assert m.validation.must_include == ("http",)


@pytest.mark.parametrize(
    ("sidecar", "fragment"),
    [
        ({"capabilities": ["root.everything"]}, "unknown capability"),
        ({"triggers": ["hi"]}, "too short"),
        ({"mode": "workflow"}, "requires a non-empty"),
        ({"tools": ["a"], "mode": "workflow", "workflow": [{"tool": "b"}]}, "not listed"),
        ({"mode": "workflow", "workflow": [{"script": "../../etc/passwd.py"}]}, "under scripts/"),
        ({"mode": "workflow", "workflow": [{"script": "scripts/x.sh"}]}, "only Python"),
        ({"max_iterations": 99}, "1-8"),
        ({"version": "not-a-version"}, "semantic version"),
        ({"depends": ["Bad_Name"]}, "depends"),
        ({"requires_amadeus": "latest"}, "requires_amadeus"),
    ],
)
def test_sidecar_validation_errors(tmp_path: Path, sidecar: dict, fragment: str) -> None:
    result = _load(write_skill(tmp_path, "bad-sidecar", sidecar=sidecar))
    assert not result.ok
    assert any(fragment in e for e in result.errors), result.errors


def test_unknown_tools_are_a_warning_not_an_error(tmp_path: Path) -> None:
    result = _load(
        write_skill(tmp_path, "s4", sidecar={"tools": ["nope_tool"]}), known_tools={"web_search"}
    )
    assert result.ok
    assert any("nope_tool" in w for w in result.warnings)


def test_content_hash_detects_changes(tmp_path: Path) -> None:
    skill = write_skill(tmp_path, "hashme", files={"references/a.md": "one"})
    before = content_hash(skill)
    (skill / "references" / "a.md").write_text("two")
    assert content_hash(skill) != before


def test_symlinked_skill_dir_rejected(tmp_path: Path) -> None:
    real = write_skill(tmp_path / "real", "linked")
    link_parent = tmp_path / "links"
    link_parent.mkdir()
    (link_parent / "linked").symlink_to(real, target_is_directory=True)
    assert not _load(link_parent / "linked").ok


@pytest.mark.parametrize(
    ("req", "current", "ok"),
    [
        (None, "6.0.0", True),
        (">=6.0", "6.0.0", True),
        (">=7", "6.0.0", False),
        ("==6.0.0", "6.0.0", True),
        ("<6", "6.0.0", False),
        ("garbage", "6.0.0", False),
    ],
)
def test_version_satisfies(req: str | None, current: str, ok: bool) -> None:
    assert version_satisfies(req, current) is ok
