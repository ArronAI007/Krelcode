"""文件系统遍历共享助手：目录剪枝规则（grep/glob 复用）。

规则对齐主流 coding agent：跳过隐藏目录（.git/.venv…）与依赖/产物目录，
避免搜索结果被垃圾淹没。
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional

from .errors import KrelcodeError

PRUNED_DIRS = {
    "node_modules", "__pycache__", "dist", "build", "target",
    "venv", "env", ".venv", "site-packages",
}


def is_pruned_dir(name: str) -> bool:
    """隐藏目录（. 开头）与依赖/产物目录都剪掉。"""
    return name.startswith(".") or name in PRUNED_DIRS


def is_hidden_file(name: str) -> bool:
    return name.startswith(".")


def filter_pruned(paths: Iterable[Path], base: Path) -> List[Path]:
    """过滤文件列表中位于剪枝目录内或自身隐藏的路径。"""
    out = []
    for p in paths:
        try:
            rel_parts = p.relative_to(base).parts
        except ValueError:
            continue
        if any(is_pruned_dir(part) for part in rel_parts[:-1]):
            continue
        if is_hidden_file(rel_parts[-1]):
            continue
        out.append(p)
    return out


# truncate_middle 已上移至 core.textutil（agent 层也复用）；此处 re-export 保持兼容
from ..core.textutil import truncate_middle as truncate_middle  # noqa: E402


def file_target_versions(
    paths: tuple[str, ...],
    *,
    workspace_root: Optional[Path] = None,
) -> dict[str, str]:
    versions: dict[str, str] = {}
    for raw in paths:
        if not raw:
            continue
        path = Path(raw).expanduser()
        if not path.is_absolute() and workspace_root is not None:
            path = workspace_root / path
        try:
            if not path.exists():
                versions[raw] = "missing"
                continue
            if not path.is_file():
                continue
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    digest.update(chunk)
            versions[raw] = digest.hexdigest()
        except OSError:
            versions[raw] = "unreadable"
    return versions


class InMemoryFileVersionRegistry:
    """Thread-safe, non-durable, per-session file digest registry."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._versions: dict[str, str] = {}

    def get(self, path: str) -> Optional[str]:
        with self._lock:
            return self._versions.get(str(path))

    def record(self, path: str, digest: str) -> None:
        key = str(path or "").strip()
        value = str(digest or "").strip()
        if not key or not value:
            return
        with self._lock:
            self._versions[key] = value

    def forget(self, path: str) -> None:
        with self._lock:
            self._versions.pop(str(path), None)


class UnsafeFileError(KrelcodeError):
    """目标不是可安全访问的普通文件。"""


class FileChangedError(KrelcodeError):
    """文件在读取与写入之间发生变化，拒绝覆盖新版本。"""


MAX_TEXT_FILE_BYTES = 10_000_000


@dataclass(frozen=True)
class FileSnapshot:
    """用于乐观并发校验的文件身份与版本快照。"""

    device: int
    inode: int
    size: int
    mtime_ns: int
    mode: int

    @classmethod
    def from_stat(cls, value: os.stat_result) -> "FileSnapshot":
        return cls(
            device=value.st_dev,
            inode=value.st_ino,
            size=value.st_size,
            mtime_ns=value.st_mtime_ns,
            mode=value.st_mode,
        )


def _validate_regular_file(path: Path, value: os.stat_result) -> None:
    if not stat.S_ISREG(value.st_mode):
        raise UnsafeFileError(f"目标不是普通文件: {path}")
    if value.st_nlink != 1:
        raise UnsafeFileError(
            f"拒绝操作硬链接文件（可能有 {value.st_nlink} 个目录项）: {path}")
    if value.st_size > MAX_TEXT_FILE_BYTES:
        raise UnsafeFileError(
            f"文件过大（{value.st_size} bytes，上限 {MAX_TEXT_FILE_BYTES}）: {path}")


def read_text_file_with_snapshot(path: Path) -> tuple[str, FileSnapshot]:
    """通过 no-follow 文件描述符读取文本，并返回一致性快照。"""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if getattr(exc, "errno", None) == errno.ELOOP:
            raise UnsafeFileError(f"拒绝跟随符号链接: {path}") from exc
        raise
    try:
        before_stat = os.fstat(fd)
        _validate_regular_file(path, before_stat)
        before = FileSnapshot.from_stat(before_stat)
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65_536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_TEXT_FILE_BYTES:
                raise UnsafeFileError(
                    f"文件读取超过上限 {MAX_TEXT_FILE_BYTES} bytes: {path}")
            chunks.append(chunk)
        after = FileSnapshot.from_stat(os.fstat(fd))
    except UnicodeDecodeError as e:
        raise ValueError(f"无法按 UTF-8 解码（可能是二进制文件）: {path.name} ({e})") from e
    finally:
        os.close(fd)

    if after != before or total != before.size:
        raise FileChangedError(f"文件读取期间发生变化: {path}")
    try:
        text = b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError as e:
        raise ValueError(f"无法按 UTF-8 解码（可能是二进制文件）: {path.name} ({e})") from e
    return text, before


def read_text_file(path: Path) -> str:
    """读文本文件；拒绝硬链接、符号链接切换和超大文件。"""
    text, _ = read_text_file_with_snapshot(path)
    return text
