"""Bundled Skill script snapshot and interpreter selection helpers."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, List

from krelcode.core.process import current_process_platform
from .manager import SkillManager
from .models import Skill, SkillError
from .selection import SkillSelectionDecision
from .package_cache import assert_package_file_matches

DEFAULT_SCRIPT_TIMEOUT = 60.0
MAX_SCRIPT_TIMEOUT = 300.0


def snapshot_script(manager: SkillManager, skill: Skill, path: Path) -> Path:
    """Copy verified bytes so execution cannot re-open a changed file."""
    data = path.read_bytes()
    manifest = manager.package_manifest(skill)
    assert_package_file_matches(manifest, skill.directory, path, data)
    return _write_snapshot(skill, path, data)


def load_script_snapshot(
    manager: SkillManager,
    name: str,
    script_path: str,
    *,
    selection: SkillSelectionDecision | None = None,
) -> tuple[Skill, Path, Path]:
    """Verify, read once, and materialize a stable script snapshot."""
    from krelcode.core.secret_guard import classify_secret_path

    skill = manager.get(name)
    if skill is None:
        raise SkillError(f"未知 skill: {name}")
    manifest = manager._verify_package(skill, selection=selection)
    path = manager._resolve_in_skill(skill, script_path)
    if not path.is_file():
        raise SkillError(f"脚本不存在: {script_path}")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise SkillError(f"读取脚本失败: {exc}") from exc
    assert_package_file_matches(manifest, skill.directory, path, data)
    category = classify_secret_path(path, skill.directory)
    if category:
        raise SkillError(f"拒绝执行敏感文件: {path.name}")
    return skill, _write_snapshot(skill, path, data), path


def _write_snapshot(skill: Skill, path: Path, data: bytes) -> Path:
    root = skill.directory.resolve()
    relative = path.resolve().relative_to(root)
    digest = hashlib.sha256(data).hexdigest()[:16]
    run_dir = root / ".krelcode-run" / f"{digest}-{uuid.uuid4().hex[:8]}"
    temp = run_dir / relative
    temp.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_temp = tempfile.mkstemp(
        prefix=".tmp-", suffix=path.suffix, dir=temp.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(raw_temp, stat.S_IMODE(path.stat().st_mode))
        os.replace(raw_temp, temp)
    except OSError:
        for candidate in (raw_temp, str(temp)):
            try:
                Path(candidate).unlink()
            except OSError:
                pass
        raise
    return temp


def remove_temp(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except OSError:
        pass
    parent = path.parent
    while parent.name != ".krelcode-run" and parent.parent != parent:
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


def script_command(path: Path) -> List[str]:
    suffix = path.suffix.lower()
    if suffix == ".py":
        return [sys.executable]
    if suffix in {".sh", ".bash"}:
        shell = shutil.which("bash") or shutil.which("sh")
        if not shell:
            raise ValueError("找不到 shell 解释器")
        return [shell]
    if suffix == ".zsh":
        zsh = shutil.which("zsh")
        if not zsh:
            raise ValueError("找不到 zsh 解释器")
        return [zsh]
    if suffix in {".bat", ".cmd"}:
        platform = current_process_platform()
        shell = platform.shell if platform.windows else (
            shutil.which("cmd.exe") or "cmd.exe")
        return [shell, "/d", "/s", "/c"]
    if suffix == ".ps1":
        powershell = shutil.which("pwsh") or shutil.which("powershell")
        if not powershell:
            raise ValueError("找不到 PowerShell 解释器")
        return [powershell, "-NoProfile", "-NonInteractive", "-File"]
    if suffix in {".js", ".mjs"}:
        node = shutil.which("node")
        if not node:
            raise ValueError("找不到 Node.js 解释器")
        return [node]
    if suffix == ".rb":
        ruby = shutil.which("ruby")
        if not ruby:
            raise ValueError("找不到 Ruby 解释器")
        return [ruby]
    if suffix == ".pl":
        perl = shutil.which("perl")
        if not perl:
            raise ValueError("找不到 Perl 解释器")
        return [perl]
    if os.access(path, os.X_OK):
        return []
    raise ValueError(f"无法判断脚本解释器（或文件不可执行）: {path.name}")


def clamp_timeout(value: Any) -> float:
    try:
        t = float(value)
    except (TypeError, ValueError):
        return DEFAULT_SCRIPT_TIMEOUT
    return max(1.0, min(t, MAX_SCRIPT_TIMEOUT))


__all__ = [
    "DEFAULT_SCRIPT_TIMEOUT",
    "load_script_snapshot",
    "MAX_SCRIPT_TIMEOUT",
    "clamp_timeout",
    "remove_temp",
    "script_command",
    "snapshot_script",
]
