"""Bounded Skill resource directory scanning."""

from __future__ import annotations

import os
from pathlib import Path
from typing import List

from .models import Skill, SkillError, SkillResource

MAX_RESOURCES = 300


def scan_skill_resources(
    skill: Skill,
    subpath: str,
    max_depth: int,
) -> List[SkillResource]:
    base = (skill.directory / (subpath or ".")).resolve()
    if not _inside(base, skill.directory.resolve()):
        raise SkillError("资源路径越出 skill 目录")
    if not base.is_dir():
        raise SkillError(f"资源目录不存在: {subpath}")
    max_depth = max(1, min(int(max_depth or 3), 8))
    root = skill.directory.resolve()
    entries: List[SkillResource] = []
    try:
        walker = os.walk(base, followlinks=False)
        for current, dirs, files in walker:
            current_path = Path(current)
            rel_depth = len(current_path.relative_to(base).parts)
            dirs[:] = [
                d for d in sorted(dirs)
                if not d.startswith(".") and rel_depth < max_depth
            ]
            for filename in sorted(files):
                path = current_path / filename
                if filename.startswith(".") or path == skill.skill_file:
                    continue
                if path.is_symlink() and not _inside(path.resolve(), root):
                    continue
                rel = path.relative_to(root).as_posix()
                entries.append(
                    SkillResource(rel, "file", path.stat().st_size))
                if len(entries) >= MAX_RESOURCES:
                    return entries
    except OSError as e:
        raise SkillError(f"无法列出资源: {e}") from e
    return entries


def resource_tree_mtime(
    skill: Skill,
    subpath: str,
    max_depth: int,
) -> tuple[tuple[str, int], ...]:
    """Directory-only recursive mtime signature for cache validation."""
    root = skill.directory.resolve()
    base = (root / (subpath or ".")).resolve()
    if not _inside(base, root) or not base.is_dir():
        return ()
    depth_limit = max(1, min(int(max_depth or 3), 8))
    result: list[tuple[str, int]] = []
    try:
        for current, dirs, _files in os.walk(base, followlinks=False):
            current_path = Path(current)
            rel_depth = len(current_path.relative_to(base).parts)
            dirs[:] = [
                d for d in sorted(dirs)
                if not d.startswith(".") and rel_depth < depth_limit
            ]
            try:
                stamp = current_path.stat().st_mtime_ns
            except OSError:
                stamp = 0
            result.append((
                current_path.relative_to(root).as_posix(), stamp))
    except OSError:
        return ()
    return tuple(result)


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


__all__ = [
    "MAX_RESOURCES",
    "resource_tree_mtime",
    "scan_skill_resources",
]
