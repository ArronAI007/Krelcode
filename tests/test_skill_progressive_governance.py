"""Progressive Skill disclosure, runtime gates and release usage evidence."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from krelcode.contracts.runtime_task import PermissionMode
from krelcode.contracts.runtime_ports import RuntimeSnapshot
from krelcode.skills import (
    SkillAvailability,
    SkillError,
    SkillManager,
    SkillReleaseStatus,
    SkillReleaseManifest,
    SkillReleaseStore,
    SkillStage,
    SkillUsageOutcome,
)
from krelcode.skills.tools import LoadSkillTool
from krelcode.safety.tool_context import ToolContext


def write_skill(
    root: Path,
    name: str,
    *,
    frontmatter: str = "",
    body: str = "BODY\n",
) -> Path:
    directory = root / name
    directory.mkdir(parents=True)
    metadata = frontmatter or f"name: {name}\ndescription: {name} skill\n"
    (directory / "SKILL.md").write_text(
        f"---\n{metadata}---\n{body}",
        encoding="utf-8",
    )
    return directory


def test_skill_can_be_discovered_but_blocked_from_execution(
    tmp_path: Path,
) -> None:
    root = tmp_path / "skills"
    write_skill(
        root,
        "deploy",
        frontmatter=(
            "name: deploy\n"
            "version: 2.1.0\n"
            "description: Deploy a reviewed service release\n"
            "owner: platform-team\n"
            "applicability: production release tasks\n"
            "required-tools: read_file,run_command\n"
            "required-permissions: filesystem:write\n"
            "supported-models: gpt-*\n"
            "acceptance-contract: deployment verification passes\n"
            "tests: deploy-fixture\n"
        ),
    )
    manager = SkillManager(
        tmp_path,
        extra_paths=[root],
        home=tmp_path / "home",
    )
    manager.set_runtime_context(
        available_tools=("read_file",),
        model="claude-3",
    )

    discovery = manager.select(
        "deploy",
        request=manager.selection_request(stage=SkillStage.DISCOVERY),
    )

    assert discovery.availability is SkillAvailability.DISCOVERABLE_ONLY
    assert discovery.missing_tools == ("run_command",)
    assert discovery.model_compatible is False
    assert "currently unavailable" in manager.prompt_index()

    tool = LoadSkillTool(manager)
    blocked = asyncio.run(tool.execute(
        {"name": "deploy"},
        ToolContext(
            workspace_root=tmp_path,
            runtime=RuntimeSnapshot(
                permission_mode=PermissionMode.READ_ONLY),
        ),
    ))
    assert blocked.is_error is True
    assert blocked.data["selection"]["availability"] == "blocked"

    manager.set_runtime_context(
        available_tools=("read_file", "run_command"),
        model="gpt-5",
    )
    permission_blocked = asyncio.run(tool.execute(
        {"name": "deploy"},
        ToolContext(
            workspace_root=tmp_path,
            runtime=RuntimeSnapshot(
                permission_mode=PermissionMode.READ_ONLY),
        ),
    ))
    assert permission_blocked.is_error is True
    assert "filesystem:write" in permission_blocked.content

    loaded = asyncio.run(tool.execute(
        {"name": "deploy"},
        ToolContext(
            workspace_root=tmp_path,
            runtime=RuntimeSnapshot(
                permission_mode=PermissionMode.AUTO_APPROVE),
        ),
    ))
    assert loaded.is_error is False
    assert 'version="2.1.0"' in loaded.content
    assert 'manifest_hash="' in loaded.content

    summary = manager.usage_summary("deploy")
    assert summary.uses == 3
    assert summary.successes == 1
    assert summary.blocked == 2


def test_deprecated_and_incompatible_environment_skills_are_blocked(
    tmp_path: Path,
) -> None:
    root = tmp_path / "skills"
    write_skill(
        root,
        "legacy",
        frontmatter=(
            "name: legacy\n"
            "description: deprecated workflow\n"
            "deprecated: true\n"
            "required-environment: docker\n"
        ),
    )
    manager = SkillManager(
        tmp_path,
        extra_paths=[root],
        home=tmp_path / "home",
    )
    manager.set_runtime_context(available_environment=("python",))

    decision = manager.select(
        "legacy",
        request=manager.selection_request(stage=SkillStage.EXECUTION),
    )

    assert decision.executable is False
    assert decision.deprecated is True
    assert decision.missing_environment == ("docker",)


def test_skill_release_requires_manifest_readiness_before_publish(
    tmp_path: Path,
) -> None:
    root = tmp_path / "skills"
    write_skill(
        root,
        "incomplete",
        frontmatter="name: incomplete\ndescription: incomplete\n",
    )
    manager = SkillManager(
        tmp_path,
        extra_paths=[root],
        home=tmp_path / "home",
    )
    skill = manager.get("incomplete")
    assert skill is not None
    store = SkillReleaseStore(tmp_path)

    draft = store.transition(skill, SkillReleaseStatus.DRAFT)
    assert draft.status is SkillReleaseStatus.DRAFT
    with pytest.raises(SkillError, match="发布条件"):
        store.transition(skill, SkillReleaseStatus.PUBLISHED)


def test_release_status_progression_and_usage_summary(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(
        root,
        "review",
        frontmatter=(
            "name: review\n"
            "version: 1.2.0\n"
            "description: Review releases\n"
            "owner: quality-team\n"
            "applicability: release reviews\n"
            "required-tools: read_file\n"
            "acceptance-contract: checklist complete\n"
            "tests: review-fixture\n"
        ),
    )
    manager = SkillManager(
        tmp_path,
        extra_paths=[root],
        home=tmp_path / "home",
    )
    manager.set_runtime_context(available_tools=("read_file",))
    skill = manager.get("review")
    assert skill is not None
    store = SkillReleaseStore(tmp_path)
    decision = manager.select(
        "review",
        request=manager.selection_request(stage=SkillStage.EXECUTION),
    )

    for status in (
        SkillReleaseStatus.TESTED,
        SkillReleaseStatus.REVIEWED,
        SkillReleaseStatus.PUBLISHED,
    ):
        store.transition(skill, status, actor="ci")
    assert store.list("review")[0].status is SkillReleaseStatus.PUBLISHED

    for outcome in (
        SkillUsageOutcome.SUCCESS,
        SkillUsageOutcome.FAILURE,
        SkillUsageOutcome.SUCCESS,
    ):
        manager.record_usage(
            decision,
            action="script_run",
            outcome=outcome,
            duration_ms=100,
        )
    summary = manager.usage_summary("review", version="1.2.0")
    assert summary.uses == 3
    assert summary.successes == 2
    assert summary.failures == 1
    assert summary.success_rate == pytest.approx(2 / 3)
    assert summary.average_duration_ms == 100

    legacy = SkillReleaseManifest.from_dict({
        "type": "skill_release",
        "schema_version": 1,
        "release_id": "legacy",
        "name": "review",
        "version": "1.0.0",
        "source": "project:skills",
        "scope": "project",
        "digest": "digest",
        "created_at": 1.0,
        "skill_markdown": "---\nname: review\n---\nBODY\n",
        "status": "released",
    })
    assert legacy.status is SkillReleaseStatus.PUBLISHED
