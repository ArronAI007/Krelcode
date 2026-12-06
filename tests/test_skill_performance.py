"""Skill discovery and package-digest caching behavior."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import krelcode.skills.manager as skill_manager_module
from krelcode.skills import SkillManager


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
    real = skill_manager_module.build_skill_package_manifest

    def counted(directory: Path, skill_file: Path):
        calls.append(skill_file.name)
        return real(directory, skill_file)

    monkeypatch.setattr(
        skill_manager_module, "build_skill_package_manifest", counted)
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
    from krelcode.agent.context.attachments import skill_catalog_attachment

    root = tmp_path / "skills"
    write_skill(root, "prompt-authoring")
    write_skill(root, "deploy")
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    decision = manager.select("prompt-authoring")
    manager.record_usage(decision, action="loaded", outcome="failure")
    manager.record_usage(decision, action="loaded", outcome="failure")
    shortlist = manager.shortlist("help with prompt authoring")
    assert "prompt-authoring" in shortlist
    assert "deploy" not in shortlist
    assert "recent failures" in shortlist
    attachment = skill_catalog_attachment(
        manager, task_goal="help with prompt authoring")
    assert attachment is not None
    assert "<skill_candidates" in attachment.content
    assert "prompt-authoring" in attachment.content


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
