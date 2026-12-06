"""Bundled Skill script snapshot and interpreter selection helpers."""

from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any, List

from ..core.process import current_process_platform
from .manager import SkillManager
from .package_cache import assert_package_file_matches

DEFAULT_SCRIPT_TIMEOUT = 60.0
MAX_SCRIPT_TIMEOUT = 300.0


def snapshot_script(manager: SkillManager, skill: Any, path: Path) -> Path:
    """Copy verified bytes so execution cannot re-open a changed file."""
    data = path.read_bytes()
    manifest = manager.package_manifest(skill)
    assert_package_file_matches(manifest, skill.directory, path, data)
    run_dir = skill.directory / ".krelcode-run"
    run_dir.mkdir(parents=True, exist_ok=True)
    fd, raw_temp = tempfile.mkstemp(
        prefix=".krelcode-script-", suffix=path.suffix, dir=run_dir)
    temp = Path(raw_temp)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(temp, stat.S_IMODE(path.stat().st_mode))
    except OSError:
        try:
            temp.unlink()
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
    "MAX_SCRIPT_TIMEOUT",
    "clamp_timeout",
    "remove_temp",
    "script_command",
    "snapshot_script",
]
