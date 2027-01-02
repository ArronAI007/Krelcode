"""文件系统遍历共享助手：目录剪枝规则（grep/glob 复用）。

规则对齐主流 coding agent：跳过隐藏目录（.git/.venv…）与依赖/产物目录，
避免搜索结果被垃圾淹没。
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, List, Mapping, Optional, Sequence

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


class ContentBlobStore:
    """Content-addressed blob storage with optional redaction and GC.

    References use the stable ``blob:sha256:<hex>`` form. Large payloads can
    live once in the blob directory while events/logs keep refs, digests and
    bounded previews instead of duplicating content.
    """

    PREFIX = "blob:sha256:"

    def __init__(
        self,
        base_path: Path,
        *,
        redactor: Optional[Callable[[str], str]] = None,
    ) -> None:
        self.base_path = Path(base_path)
        self.root = self.base_path / "sha256"
        self.redactor = redactor
        self._lock = threading.RLock()

    def _redact(self, text: str) -> str:
        return self.redactor(text) if self.redactor is not None else text

    def put_bytes(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        target = self.root / digest
        with self._lock:
            if not target.exists():
                self.root.mkdir(parents=True, exist_ok=True)
                tmp = target.with_name(target.name + f".tmp-{threading.get_ident()}")
                tmp.write_bytes(data)
                try:
                    tmp.replace(target)
                except OSError:
                    tmp.unlink(missing_ok=True)
                    if not target.exists():
                        raise
        return f"{self.PREFIX}{digest}"

    def put_text(self, text: str) -> str:
        return self.put_bytes(self._redact(str(text)).encode("utf-8"))

    def put_json(self, value: object) -> str:
        canonical = json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            default=str)
        return self.put_bytes(self._redact(canonical).encode("utf-8"))

    @classmethod
    def parse_ref(cls, ref: str) -> str:
        text = str(ref or "")
        if not text.startswith(cls.PREFIX):
            raise ValueError("非法 blob 引用")
        digest = text[len(cls.PREFIX):]
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise ValueError("非法 blob digest")
        return digest

    def path_for(self, ref: str) -> Path:
        return self.root / self.parse_ref(ref)

    def exists(self, ref: str) -> bool:
        try:
            return self.path_for(ref).is_file()
        except ValueError:
            return False

    def get_bytes(self, ref: str) -> bytes:
        path = self.path_for(ref)
        if not path.is_file():
            raise FileNotFoundError(f"blob 不存在: {ref}")
        return path.read_bytes()

    def get_text(self, ref: str) -> str:
        return self.get_bytes(ref).decode("utf-8", errors="replace")

    def get_json(self, ref: str) -> object:
        return json.loads(self.get_text(ref))

    def stats(self) -> dict[str, int]:
        count = 0
        total = 0
        if self.root.is_dir():
            for path in self.root.iterdir():
                if not path.is_file():
                    continue
                count += 1
                try:
                    total += path.stat().st_size
                except OSError:
                    continue
        return {"count": count, "total_bytes": total}

    def prune(
        self,
        referenced: Iterable[str],
        *,
        dry_run: bool = False,
    ) -> dict[str, object]:
        keep = {self.parse_ref(ref) for ref in referenced if str(ref).startswith(self.PREFIX)}
        removed: list[str] = []
        kept = 0
        freed = 0
        if not self.root.is_dir():
            return {"removed": [], "kept": 0, "freed_bytes": 0,
                    "dry_run": bool(dry_run)}
        for path in sorted(self.root.iterdir()):
            if not path.is_file() or len(path.name) != 64:
                continue
            if path.name in keep:
                kept += 1
                continue
            try:
                size = path.stat().st_size
                if not dry_run:
                    path.unlink(missing_ok=True)
                removed.append(path.name)
                freed += size
            except OSError:
                continue
        return {"removed": removed, "kept": kept, "freed_bytes": freed,
                "dry_run": bool(dry_run)}


__all__ = [name for name in globals() if not name.startswith("_") and name
           not in {"errno", "hashlib", "json", "os", "stat", "threading",
                   "dataclass", "Path", "Callable", "Iterable", "List",
                   "Mapping", "Optional", "Sequence"}]
