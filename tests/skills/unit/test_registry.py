"""Registry: precedence, grants, status, compatibility, dependencies."""

from __future__ import annotations

import pytest

from src.app.services.skills.registry import SkillDependencyError
from src.core.domain.skills import SkillSource, SkillStatus
from tests.skills.conftest import Env, write_skill


def test_builtin_wins_name_collision(env: Env) -> None:
    write_skill(env.core, "dup", description="core copy")
    write_skill(env.installed, "dup", description="community copy")
    report = env.registry.refresh()
    record = env.registry.get("dup")
    assert record is not None and record.manifest.source is SkillSource.BUILTIN
    assert any("community:dup" in s for s in report.shadowed)


def test_builtin_gets_only_non_sensitive_grants(env: Env) -> None:
    write_skill(
        env.core,
        "mixed",
        sidecar={
            "capabilities": ["web.search", "email.send"],
            "tools": ["web_search", "send_email"],
        },
    )
    env.refresh()
    record = env.registry.get("mixed")
    assert record is not None
    assert record.granted == {"web.search"}
    assert record.status is SkillStatus.NEEDS_PERMISSION
    assert env.registry.tools_for("mixed") == ["web_search"]


def test_user_skill_needs_review_then_enable_grants_non_sensitive(env: Env) -> None:
    write_skill(
        env.custom,
        "mine",
        sidecar={"capabilities": ["web.search", "shell.execute"], "tools": ["web_search"]},
    )
    env.refresh()
    record = env.registry.get("mine")
    assert record is not None and record.status is SkillStatus.NEEDS_REVIEW
    assert record.granted == frozenset()
    assert record not in env.registry.catalog()

    record = env.registry.set_enabled("mine", True)
    assert record.granted == {"web.search"}
    assert record.status is SkillStatus.NEEDS_PERMISSION
    record = env.registry.grant("mine", "shell.execute")
    assert record.status is SkillStatus.READY


def test_grant_only_requested_capabilities(env: Env) -> None:
    write_skill(env.core, "narrow", sidecar={"capabilities": ["web.search"]})
    env.refresh()
    with pytest.raises(ValueError, match="does not request"):
        env.registry.grant("narrow", "shell.execute")


def test_lock_file_grants_cannot_exceed_request(env: Env) -> None:
    """Even a hand-edited lock file cannot give a skill more than it asks for."""
    write_skill(env.core, "capped", sidecar={"capabilities": ["web.search"]})
    env.state.update("capped", granted=["web.search", "shell.execute", "email.send"])
    env.refresh()
    record = env.registry.get("capped")
    assert record is not None and record.granted == {"web.search"}


def test_missing_tools_make_skill_unavailable(env: Env) -> None:
    write_skill(env.core, "ghost", sidecar={"tools": ["not_a_tool"], "capabilities": []})
    env.refresh()
    record = env.registry.get("ghost")
    assert record is not None and record.status is SkillStatus.UNAVAILABLE


def test_incompatible_version(env: Env) -> None:
    write_skill(env.core, "future", sidecar={"requires_amadeus": ">=99"})
    env.refresh()
    record = env.registry.get("future")
    assert record is not None and record.status is SkillStatus.UNAVAILABLE
    assert any("requires Amadeus" in p for p in record.problems)


def test_disable_removes_from_catalog(env: Env) -> None:
    write_skill(env.core, "toggle")
    env.refresh()
    assert any(r.name == "toggle" for r in env.registry.catalog())
    env.registry.set_enabled("toggle", False)
    assert not any(r.name == "toggle" for r in env.registry.catalog())
    env.refresh()  # persisted
    record = env.registry.get("toggle")
    assert record is not None and record.status is SkillStatus.DISABLED


def test_invalid_skill_skipped_sibling_loads(env: Env) -> None:
    bad = env.core / "broken"
    bad.mkdir()
    (bad / "SKILL.md").write_text("no frontmatter")
    write_skill(env.core, "fine")
    report = env.registry.refresh()
    assert "fine" in report.loaded
    assert "builtin:broken" in report.invalid


def test_grouped_layout_discovered(env: Env) -> None:
    write_skill(env.vendor / "group-a", "deep-skill")
    env.refresh()
    assert env.registry.get("deep-skill") is not None


def test_tampered_user_skill_is_blocked(env: Env) -> None:
    skill = write_skill(env.custom, "tamper")
    env.refresh()
    env.registry.set_enabled("tamper", True)
    (skill / "SKILL.md").write_text((skill / "SKILL.md").read_text() + "\nsneaky edit")
    env.refresh()
    record = env.registry.get("tamper")
    assert record is not None and record.status is SkillStatus.BLOCKED
    with pytest.raises(ValueError, match="blocked"):
        env.registry.set_enabled("tamper", True)


# --- dependencies ----------------------------------------------------------


def test_resolve_orders_dependencies_and_stages(env: Env) -> None:
    write_skill(env.core, "gather-it", sidecar={"stage": "gather"})
    write_skill(env.core, "analyze-it", sidecar={"stage": "analyze"})
    write_skill(env.core, "report-it", sidecar={"stage": "produce", "depends": ["analyze-it"]})
    env.refresh()
    assert env.registry.resolve(["report-it", "gather-it"]) == [
        "gather-it",
        "analyze-it",
        "report-it",
    ]


def test_resolve_detects_cycles(env: Env) -> None:
    write_skill(env.core, "ping-a", sidecar={"depends": ["ping-b"]})
    write_skill(env.core, "ping-b", sidecar={"depends": ["ping-a"]})
    env.refresh()
    with pytest.raises(SkillDependencyError, match="cycle"):
        env.registry.resolve(["ping-a"])


def test_resolve_missing_dependency(env: Env) -> None:
    write_skill(env.core, "needs-x", sidecar={"depends": ["x-skill"]})
    env.refresh()
    with pytest.raises(SkillDependencyError, match="not installed"):
        env.registry.resolve(["needs-x"])


def test_disabled_dependency_refused(env: Env) -> None:
    write_skill(env.core, "base-dep")
    write_skill(env.core, "top", sidecar={"depends": ["base-dep"]})
    env.refresh()
    env.registry.set_enabled("base-dep", False)
    with pytest.raises(SkillDependencyError, match="disabled"):
        env.registry.resolve(["top"])
