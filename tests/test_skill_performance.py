"""Skill discovery and package-digest caching behavior."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import krelcode.execution.skills.package as package_module
import krelcode.execution.skills.package_cache as package_cache_module
from krelcode.contracts.runtime_ports import RuntimeSnapshot
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.skills import SkillError, SkillManager
from krelcode.execution.skills.selection import SkillSelectionRequest, SkillStage
from krelcode.execution.skills.tools import LoadSkillTool


def write_skill(root: Path, name: str) -> None:
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name} workflow\n---\n"
        "BODY\n",
        encoding="utf-8",
    )
    (directory / "reference.md").write_text(
        "reference\n", encoding="utf-8")


def test_discovery_defers_package_hashing_until_load(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    write_skill(root, "demo")
    calls: list[str] = []
    real = package_cache_module.build_skill_package_manifest

    def counted(directory: Path, skill_file: Path):
        calls.append(skill_file.name)
        return real(directory, skill_file)

    monkeypatch.setattr(
        package_cache_module, "build_skill_package_manifest", counted)
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    assert calls == []
    assert "demo" in manager.prompt_index()
    assert calls == []

    manager.load("demo")
    manager.load("demo")
    assert len(calls) == 1


def test_prompt_index_reuses_runtime_revision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    write_skill(root, "demo")
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    original = manager.select
    calls = 0

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(manager, "select", counted)
    first = manager.prompt_index()
    second = manager.prompt_index()
    assert first == second
    assert calls == 1
    manager.update_runtime_context(model="new-model")
    manager.prompt_index()
    assert calls == 2


def test_shortlist_ranks_task_specific_names_and_injects_candidates(tmp_path: Path) -> None:
    from krelcode.decision.agent.context.attachments import skill_catalog_attachment

    root = tmp_path / "skills"
    write_skill(root, "prompt-authoring")
    write_skill(root, "deploy")
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    decision = manager.select("prompt-authoring")
    manager.record_usage(decision, action="loaded", outcome="failure")
    manager.record_usage(decision, action="loaded", outcome="failure")
    manager.usage_records()
    shortlist = manager.shortlist("help with prompt authoring")
    assert "prompt-authoring" in shortlist
    assert "deploy" not in shortlist
    assert "recent failures" in shortlist
    attachment = skill_catalog_attachment(
        manager, task_goal="help with prompt authoring")
    assert attachment is not None
    assert "<skill_candidates" in attachment.content
    assert "prompt-authoring" in attachment.content


def test_load_is_deduplicated_within_one_turn(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "demo")
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    request = SkillSelectionRequest(stage=SkillStage.EXECUTION, task_id="turn-1")
    decision = manager.select("demo", request=request)
    first = manager.load("demo", "same args", selection=decision)
    second = manager.load("demo", "same args", selection=decision)
    assert "<skill " in first
    assert "BODY" in first
    assert 'already_loaded="true"' in second
    assert "BODY" not in second


def test_load_rejects_body_changed_after_selection(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "demo")
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    decision = manager.select("demo")
    skill = manager.get("demo")
    assert skill is not None
    skill.skill_file.write_text(
        "---\nname: demo\ndescription: demo workflow\n---\nCHANGED\n",
        encoding="utf-8",
    )
    with pytest.raises(SkillError, match="发生变化|已变化"):
        manager.load("demo", selection=decision)


def test_usage_recording_can_run_off_the_event_loop(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "demo")
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    decision = manager.select("demo")
    asyncio.run(manager.record_usage_async(
        decision, action="loaded", outcome="success"))
    records = manager.usage_store.list("demo")
    assert len(records) == 1
    assert records[0].outcome.value == "success"


def test_load_tool_reuses_same_turn_selection_and_content(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "demo")
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    tool = LoadSkillTool(manager)
    ctx = ToolContext(
        workspace_root=tmp_path,
        runtime=RuntimeSnapshot(turn_id="turn-1", session_id="session-1"),
    )
    first = asyncio.run(tool.execute({"name": "demo"}, ctx))
    second = asyncio.run(tool.execute({"name": "demo"}, ctx))
    assert first.is_error is False
    assert second.is_error is False
    assert "BODY" in first.content
    assert 'already_loaded="true"' in second.content
    assert "BODY" not in second.content


def test_load_failure_is_recorded_in_usage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    write_skill(root, "demo")
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    tool = LoadSkillTool(manager)
    ctx = ToolContext(
        workspace_root=tmp_path,
        runtime=RuntimeSnapshot(turn_id="turn-1", session_id="session-1"),
    )

    def fail(*args, **kwargs):
        raise SkillError("load failed")

    monkeypatch.setattr(manager, "load", fail)
    result = asyncio.run(tool.execute({"name": "demo"}, ctx))
    assert result.is_error is True
    records = manager.usage_store.list("demo")
    assert any(record.outcome.value == "failure" for record in records)


def test_load_tool_does_not_enumerate_resources(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "demo")
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    result = asyncio.run(LoadSkillTool(manager).execute(
        {"name": "demo"},
        ToolContext(workspace_root=tmp_path),
    ))
    assert result.is_error is False
    assert "reference.md" not in result.content
    assert "call skill(action=\"resources\")" in result.content


def test_load_content_and_arguments_have_token_budgets(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    skill_dir = root / "large"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: large\ndescription: large workflow\n---\n"
        + "\n$ARGUMENTS\n",
        encoding="utf-8",
    )
    body_dir = root / "big-body"
    body_dir.mkdir(parents=True)
    (body_dir / "SKILL.md").write_text(
        "---\nname: big-body\ndescription: big workflow\n---\n"
        + ("body " * 30_000),
        encoding="utf-8",
    )
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    loaded = manager.load("large", "a" * 100_000)
    assert "arguments truncated" in loaded
    body_loaded = manager.load("big-body")
    assert "skill body truncated" in body_loaded


def test_load_fails_closed_when_allowed_tools_cannot_be_enforced(
    tmp_path: Path,
) -> None:
    root = tmp_path / "skills"
    skill_dir = root / "restricted"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: restricted\ndescription: restricted workflow\n"
        "allowed-tools: [read_file]\n---\nBODY\n",
        encoding="utf-8",
    )
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    result = asyncio.run(LoadSkillTool(manager).execute(
        {"name": "restricted"},
        ToolContext(workspace_root=tmp_path),
    ))
    assert result.is_error is True
    assert result.data["allowed_tools_unenforceable"] is True


def test_package_signature_reuses_directory_listings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    write_skill(root, "demo")
    skill_dir = root / "demo"
    index = package_module.PackageDirectoryIndex()
    first = package_module.package_stat_signature(
        skill_dir, skill_dir / "SKILL.md", index=index)
    calls = 0
    original = package_module.os.listdir

    def counted(path):
        nonlocal calls
        calls += 1
        return original(path)

    monkeypatch.setattr(package_module.os, "listdir", counted)
    second = package_module.package_stat_signature(
        skill_dir, skill_dir / "SKILL.md", index=index)
    assert second == first
    assert calls == 0
    (skill_dir / "new.txt").write_text("new", encoding="utf-8")
    third = package_module.package_stat_signature(
        skill_dir, skill_dir / "SKILL.md", index=index)
    assert third != first
    assert calls >= 1


def test_selection_failure_is_recorded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    write_skill(root, "demo")
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    tool = LoadSkillTool(manager)
    ctx = ToolContext(
        workspace_root=tmp_path,
        runtime=RuntimeSnapshot(turn_id="turn-1", session_id="session-1"),
    )

    def fail(*args, **kwargs):
        raise SkillError("package changed")

    monkeypatch.setattr(manager, "select", fail)
    result = asyncio.run(tool.execute({"name": "demo"}, ctx))
    assert result.is_error is True
    records = manager.usage_store.list("demo")
    assert any(record.outcome.value == "failure" for record in records)


def test_body_cache_detects_same_size_and_mtime_change(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    directory = root / "demo"
    directory.mkdir(parents=True)
    skill_file = directory / "SKILL.md"
    skill_file.write_text(
        "---\nname: demo\ndescription: demo\n---\nAAAA\n",
        encoding="utf-8",
    )
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    manager.load("demo")
    info = skill_file.stat()
    skill_file.write_text(
        "---\nname: demo\ndescription: demo\n---\nBBBB\n",
        encoding="utf-8",
    )
    import os
    os.utime(skill_file, ns=(info.st_atime_ns, info.st_mtime_ns))
    with pytest.raises(SkillError):
        manager.load("demo")


def test_resource_cache_invalidates_on_file_size_change(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "demo")
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    first = manager.list_resources("demo")
    reference = root / "demo" / "reference.md"
    reference.write_text("a much longer reference\n", encoding="utf-8")
    second = manager.list_resources("demo")
    before = next(item.size for item in first if item.path == "reference.md")
    after = next(item.size for item in second if item.path == "reference.md")
    assert after > before
