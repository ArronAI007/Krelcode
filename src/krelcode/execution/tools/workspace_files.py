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
