"""Versioned Skill release manifests and rollback."""

from __future__ import annotations

from pathlib import Path

import pytest

import krelcode.execution.skills.release as release_module
from krelcode.execution.skills import SkillError, SkillManager, SkillReleaseStore


def test_skill_release_records_versions_and_rolls_back(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    skill_dir = root / "review"
    skill_dir.mkdir(parents=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(
        "---\nname: review\nversion: 1.0.0\ndescription: Review changes\n---\n"
        "Use checklist v1.\n",
        encoding="utf-8",
    )
    (skill_dir / "scripts").mkdir()
    script = skill_dir / "scripts" / "check.sh"
    script.write_text("echo v1\n", encoding="utf-8")
    script.chmod(0o755)
    (skill_dir / "templates").mkdir()
    template = skill_dir / "templates" / "report.md"
    template.write_text("report v1\n", encoding="utf-8")
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    skill = manager.get("review")
    assert skill is not None
    store = SkillReleaseStore(tmp_path)

    first = store.record(skill)
    assert first.package_snapshot_id == first.digest
    assert {
        item["path"] for item in first.package_files
    } == {
        "SKILL.md", "scripts/check.sh", "templates/report.md"}
    skill_file.write_text(
        "---\nname: review\nversion: 2.0.0\ndescription: Review changes\n---\n"
        "Use checklist v2.\n",
        encoding="utf-8",
    )
    script.write_text("echo v2\n", encoding="utf-8")
    template.write_text("report v2\n", encoding="utf-8")
    (skill_dir / "scripts" / "extra.sh").write_text(
        "echo extra\n", encoding="utf-8")
    manager.reload()
    second_skill = manager.get("review")
    assert second_skill is not None
    second = store.record(second_skill)
    assert second.digest != first.digest

    releases = store.list("review")
    assert [item.release_id for item in releases] == [
        second.release_id, first.release_id]

    restored = store.rollback(second_skill)
    assert restored.release_id == first.release_id
    assert "checklist v1" in skill_file.read_text(encoding="utf-8")
    assert script.read_text(encoding="utf-8") == "echo v1\n"
    assert script.stat().st_mode & 0o777 == 0o755
    assert template.read_text(encoding="utf-8") == "report v1\n"
    assert not (skill_dir / "scripts" / "extra.sh").exists()
    assert store.list("review")[0].skill_markdown.startswith("---")


def test_skill_load_detects_package_drift_after_discovery(
    tmp_path: Path,
) -> None:
    root = tmp_path / "skills"
    skill_dir = root / "review"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: review\ndescription: Review changes\n---\n"
        "Use the script.\n",
        encoding="utf-8",
    )
    script = skill_dir / "run.sh"
    script.write_text("echo safe\n", encoding="utf-8")
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    assert manager.get("review") is not None

    script.write_text("echo changed\n", encoding="utf-8")

    with pytest.raises(SkillError, match="package 内容已变化"):
        manager.load("review")


def test_failed_package_restore_keeps_current_skill_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    skill_dir = root / "review"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: review\ndescription: Review changes\n---\n"
        "v1\n",
        encoding="utf-8",
    )
    script = skill_dir / "run.sh"
    script.write_text("echo v1\n", encoding="utf-8")
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    skill = manager.get("review")
    assert skill is not None
    store = SkillReleaseStore(tmp_path)
    first = store.record(skill)

    script.write_text("echo v2\n", encoding="utf-8")
    manager.reload()
    current = manager.get("review")
    assert current is not None

    def fail_replace(source: Path, target: Path) -> None:
        del source, target
        raise OSError("replace unavailable")

    monkeypatch.setattr(release_module.os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace unavailable"):
        store.rollback(current, first.release_id)

    assert script.read_text(encoding="utf-8") == "echo v2\n"
    assert (skill_dir / "SKILL.md").is_file()


def test_skill_package_release_rejects_secret_files(
    tmp_path: Path,
) -> None:
    root = tmp_path / "skills"
    skill_dir = root / "review"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: review\ndescription: Review changes\n---\n",
        encoding="utf-8",
    )
    (skill_dir / ".env").write_text(
        "TOKEN=must-not-be-snapshotted\n",
        encoding="utf-8",
    )
    manager = SkillManager(tmp_path, extra_paths=[root], home=tmp_path / "home")
    skill = manager.get("review")
    assert skill is not None

    with pytest.raises(SkillError, match="敏感文件"):
        SkillReleaseStore(tmp_path).record(skill)
