"""工作区文件遍历的唯一实现（检索类工具共用）。

历史上 ``grep`` / ``find_refs`` / ``repo_map`` / ``check_syntax`` 各自写了一遍
``os.walk`` + 隐藏/剪枝 + ``safe_file_in_workspace`` + ``classify_secret_path``。
安全过滤本身不贵，贵在它们内部的路径处理：每个文件两次 ``Path.resolve()``、
一次 ``relative_to``、六十多次 ``fnmatch``。实测 1577 个文件耗时 1.3s，其中
99% 花在重复的 realpath 上。

本模块只做一次：walk 时按字符串拼出相对路径 → 相对路径判定敏感等级
（``classify_secret_relative``，无系统调用）→ 只在文件是 symlink 时才
``resolve``。安全语义不变：指向工作区外的 symlink、非普通文件、硬链接、
敏感路径、隐藏与依赖目录全部照旧排除。
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Iterator, Optional

from krelcode.contracts.tool import TurnAbortSignal
from krelcode.core.secret_guard import classify_secret_relative
from krelcode.core.fsutils import is_hidden_file, is_pruned_dir

__all__ = [
    "WorkspaceFile",
    "iter_workspace_files",
    "resolve_in_workspace_file",
    "workspace_tree_stats",
]


@dataclass(frozen=True)
class WorkspaceFile:
    """一个已通过安全过滤的工作区文件。"""

    #: 可直接打开的路径（symlink 已解析；否则就是遍历路径本身）
    path: Path
    #: 工作区相对路径（posix 形式），已用于敏感等级判定
    relative: str
    size: int
    mtime_ns: int
    ctime_ns: int
    mode: int
    device: int
    inode: int


def resolve_in_workspace_file(
    path: Path,
    root: Path,
    *,
    prefix: Optional[str] = None,
) -> Optional[WorkspaceFile]:
    """把单个路径解析成安全文件；不满足边界条件时返回 None。

    ``root`` 必须是已解析的工作区根；``prefix`` 是 ``str(root) + os.sep``，
    由遍历器复用以省掉每个文件一次字符串拼接。
    """
    try:
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode):
            resolved = Path(path).resolve(strict=True)
            info = os.stat(resolved)
            text = str(resolved)
        else:
            resolved = path
            text = str(path)
    except (OSError, RuntimeError, ValueError):
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return None
    root_text = str(root)
    if text == root_text:
        return None
    lead = prefix if prefix is not None else root_text + os.sep
    if text.startswith(lead):
        relative = text[len(lead):].replace(os.sep, "/")
    else:
        # 罕见路径（含中间 symlink 组件或大小写差异）：退回真实路径判定。
        try:
            resolved = Path(path).resolve(strict=True)
            info = os.stat(resolved)
        except (OSError, RuntimeError, ValueError):
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None
        try:
            relative = resolved.relative_to(root).as_posix()
        except ValueError:
            return None
    return WorkspaceFile(
        path=resolved,
        relative=relative,
        size=int(info.st_size),
        mtime_ns=int(info.st_mtime_ns),
        ctime_ns=int(info.st_ctime_ns),
        # 与 IndexFingerprint.from_stat 对齐：只保留权限位，避免类型位造成
        # "读到一半文件变了"的假阳性。
        mode=int(stat.S_IMODE(info.st_mode)),
        device=int(info.st_dev),
        inode=int(info.st_ino),
    )


def iter_workspace_files(
    *,
    base: Path,
    workspace_root: Path,
    suffixes: Optional[frozenset[str]] = None,
    include: Optional[str] = None,
    max_bytes: Optional[int] = None,
    abort: Optional[TurnAbortSignal] = None,
) -> Iterator[WorkspaceFile]:
    """按字典序产出通过安全过滤的文件。

    - ``suffixes``：只保留这些后缀（小写比较，如 ``frozenset({".py"})``）；
    - ``include``：文件名 glob（如 ``"*.py"``）；
    - ``max_bytes``：跳过超限文件（不读取内容）。
    """
    root = Path(workspace_root).resolve()
    start = Path(base).resolve()
    prefix = str(root) + os.sep
    for current, dirs, files in os.walk(start):
        if abort is not None:
            abort.check()
        dirs[:] = sorted(
            name for name in dirs
            if not is_pruned_dir(name)
            and not Path(current, name).is_symlink()
        )
        for name in sorted(files):
            if abort is not None:
                abort.check()
            if is_hidden_file(name):
                continue
            if suffixes is not None and Path(name).suffix.lower() not in suffixes:
                continue
            if include is not None and not fnmatch(name, include):
                continue
            entry = resolve_in_workspace_file(
                Path(current) / name, root, prefix=prefix)
            if entry is None:
                continue
            if max_bytes is not None and entry.size > max_bytes:
                continue
            if classify_secret_relative(entry.relative) is not None:
                continue
            yield entry


def workspace_tree_stats(
    *,
    base: Path,
    workspace_root: Path,
    abort: Optional[TurnAbortSignal] = None,
) -> dict[str, object]:
    """Count workspace entries safely without descending hidden/internal dirs.

    Hidden directories (including ``.krelcode`` workspace state and ``.git``)
    and pruned dependency directories are never traversed.  Top-level hidden
    entries are still counted/reported so callers can distinguish visible from
    all entries without paying the cost of scanning runtime state.
    """
    root = Path(workspace_root).resolve()
    start = Path(base).resolve()
    try:
        relative_base = start.relative_to(root).as_posix()
    except ValueError:
        relative_base = "."
    if relative_base == ".":
        relative_base = "."

    def check() -> None:
        if abort is not None:
            abort.check()

    top_visible_files = 0
    top_visible_dirs = 0
    top_hidden_files = 0
    top_hidden_dirs = 0
    hidden_files: list[str] = []
    hidden_dirs: list[str] = []
    by_top_level: dict[str, dict[str, int]] = {}
    with os.scandir(start) as entries:
        ordered = sorted(entries, key=lambda item: item.name)
        for entry in ordered:
            check()
            path = Path(entry.path)
            if path.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                if is_hidden_file(entry.name):
                    top_hidden_dirs += 1
                    hidden_dirs.append(entry.name)
                else:
                    top_visible_dirs += 1
                    if not is_pruned_dir(entry.name) and entry.name not in by_top_level:
                        by_top_level[entry.name] = {
                            "visible_files": 0,
                            "hidden_files": 0,
                            "visible_dirs": 0,
                        }
            elif entry.is_file(follow_symlinks=False):
                if is_hidden_file(entry.name):
                    top_hidden_files += 1
                    hidden_files.append(entry.name)
                else:
                    top_visible_files += 1

    total_visible_files = 0
    total_hidden_files = 0
    total_visible_dirs = 0
    excluded_top_dirs: list[str] = []
    for current, dirs, files in os.walk(start, topdown=True, followlinks=False):
        check()
        current_path = Path(current)
        is_root = current_path == start
        kept_dirs: list[str] = []
        for name in sorted(dirs):
            check()
            path = current_path / name
            if path.is_symlink() or is_pruned_dir(name):
                if is_root and name.startswith("."):
                    excluded_top_dirs.append(name)
                continue
            kept_dirs.append(name)
        dirs[:] = kept_dirs
        total_visible_dirs += len(kept_dirs)
        relative_current = current_path.relative_to(start)
        top = (
            relative_current.parts[0]
            if relative_current.parts else ""
        )
        if top and top in by_top_level:
            by_top_level[top]["visible_dirs"] += len(kept_dirs)
        for name in sorted(files):
            check()
            path = current_path / name
            if path.is_symlink():
                continue
            try:
                info = path.stat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            is_hidden = is_hidden_file(name)
            if is_hidden:
                total_hidden_files += 1
            else:
                total_visible_files += 1
            if top and top in by_top_level:
                bucket = by_top_level[top]
                key = "hidden_files" if is_hidden else "visible_files"
                bucket[key] += 1
    return {
        "relative_path": relative_base,
        "top_level": {
            "visible_entries": top_visible_files + top_visible_dirs,
            "visible_files": top_visible_files,
            "visible_dirs": top_visible_dirs,
            "hidden_entries": top_hidden_files + top_hidden_dirs,
            "hidden_files": top_hidden_files,
            "hidden_dirs": top_hidden_dirs,
            "hidden_file_names": hidden_files[:50],
            "hidden_dir_names": hidden_dirs[:50],
        },
        "recursive": {
            "visible_files": total_visible_files,
            "hidden_files": total_hidden_files,
            "visible_dirs": total_visible_dirs,
        },
        "by_top_level": by_top_level,
        "excluded_top_level_dirs": sorted(set(excluded_top_dirs)),
    }
