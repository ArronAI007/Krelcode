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
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, List, Mapping, Optional, Sequence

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


class DerivedResultStore:
    """Shared cache/budget store for derived summary, judge and similar views."""

    def __init__(
        self,
        cache_root: Path,
        *,
        budget_root: Optional[Path] = None,
        max_calls_per_run: int = 5,
        cache_ttl_seconds: int = 3600,
    ) -> None:
        self.cache_root = Path(cache_root)
        self.budget_root = Path(budget_root) if budget_root is not None else self.cache_root / "budget"
        self.max_calls_per_run = max(1, min(int(max_calls_per_run), 100))
        self.cache_ttl_seconds = max(0, int(cache_ttl_seconds))
        self._lock = threading.RLock()

    @staticmethod
    def safe_key(value: str) -> str:
        safe = "".join(ch for ch in str(value or "") if ch.isalnum() or ch in "-_.")
        return safe.strip(".") or "run"

    @staticmethod
    def digest(value: object) -> str:
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), default=str)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def cache_path(self, run_id: str, cache_key: str) -> Path:
        return self.cache_root / self.safe_key(run_id) / f"{cache_key}.json"

    def budget_path(self, run_id: str) -> Path:
        return self.budget_root / f"{self.safe_key(run_id)}.json"

    def get_cached(self, run_id: str, cache_key: str, *, now: Optional[float] = None) -> Optional[dict[str, object]]:
        path = self.cache_path(run_id, cache_key)
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, Mapping):
            return None
        timestamp = float(str(raw.get("generated_at") or 0.0))
        current = time.time() if now is None else float(now)
        if self.cache_ttl_seconds > 0 and timestamp and current - timestamp > self.cache_ttl_seconds:
            return None
        return dict(raw)

    def put_cached(self, run_id: str, cache_key: str, payload: Mapping[str, object]) -> Path:
        path = self.cache_path(run_id, cache_key)
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + f".tmp-{uuid.uuid4().hex[:6]}")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
            try:
                tmp.chmod(0o600)
            except OSError:
                pass
            tmp.replace(path)
        return path

    def _read_calls(self, run_id: str) -> list[float]:
        path = self.budget_path(run_id)
        if not path.is_file():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        calls = raw.get("calls") if isinstance(raw, Mapping) else None
        return [float(item) for item in calls if isinstance(item, (int, float))] if isinstance(calls, list) else []

    def budget_status(self, run_id: str) -> dict[str, object]:
        calls = self._read_calls(run_id)
        return {"used": len(calls), "max": self.max_calls_per_run,
                "remaining": max(0, self.max_calls_per_run - len(calls)),
                "allowed": len(calls) < self.max_calls_per_run}

    def reserve_budget(self, run_id: str, *, now: Optional[float] = None) -> dict[str, object]:
        current = time.time() if now is None else float(now)
        with self._lock:
            calls = self._read_calls(run_id)
            if len(calls) >= self.max_calls_per_run:
                return {"used": len(calls), "max": self.max_calls_per_run,
                        "remaining": 0, "allowed": False}
            calls.append(current)
            path = self.budget_path(run_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + f".tmp-{uuid.uuid4().hex[:6]}")
            tmp.write_text(json.dumps({"calls": calls[-100:]}, ensure_ascii=False), encoding="utf-8")
            try:
                tmp.chmod(0o600)
            except OSError:
                pass
            tmp.replace(path)
            return {"used": len(calls), "max": self.max_calls_per_run,
                    "remaining": max(0, self.max_calls_per_run - len(calls)),
                    "allowed": True}


def run_providers_parallel(
    providers: Sequence[object],
    payload: Mapping[str, object],
    *,
    timeout_seconds: float = 5.0,
    method: str = "judge",
) -> dict[str, object]:
    """Run providers concurrently with a bounded timeout and visible degradation."""
    deadline = time.monotonic() + max(0.05, float(timeout_seconds))
    results: list[Optional[dict[str, object]]] = [None] * len(providers)
    threads: list[threading.Thread] = []

    def worker(index: int, provider: object) -> None:
        started = time.monotonic()
        name = str(getattr(provider, "name", "") or type(provider).__name__)
        try:
            fn = getattr(provider, method, None)
            if not callable(fn):
                if method == "judge" and callable(provider):
                    fn = provider
                else:
                    raise TypeError(f"provider 缺少方法 {method}")
            result = fn(payload)
            results[index] = {
                "provider": name, "succeeded": True, "result": result,
                "timed_out": False, "error": "",
                "elapsed_ms": round((time.monotonic() - started) * 1000.0, 3),
            }
        except Exception as exc:
            results[index] = {
                "provider": name, "succeeded": False, "result": None,
                "timed_out": False, "error": f"{type(exc).__name__}: {exc}",
                "elapsed_ms": round((time.monotonic() - started) * 1000.0, 3),
            }

    for index, provider in enumerate(providers):
        thread = threading.Thread(target=worker, args=(index, provider), daemon=True)
        thread.start()
        threads.append(thread)
    for thread in threads:
        remaining = max(0.0, deadline - time.monotonic())
        thread.join(remaining)
    normalized: list[dict[str, object]] = []
    for index, provider in enumerate(providers):
        current = results[index]
        if current is not None:
            normalized.append(current)
            continue
        name = str(getattr(provider, "name", "") or type(provider).__name__)
        normalized.append({
            "provider": name, "succeeded": False, "result": None,
            "timed_out": True, "error": "timeout",
            "elapsed_ms": round(max(0.0, float(timeout_seconds)) * 1000.0, 3),
        })
    succeeded = sum(1 for item in normalized if item.get("succeeded"))
    failed = len(normalized) - succeeded
    timed_out = sum(1 for item in normalized if item.get("timed_out"))
    return {
        "schema": "parallel-provider-results-v1",
        "results": normalized,
        "provider_count": len(providers),
        "succeeded": succeeded,
        "failed": failed,
        "timed_out": timed_out,
        "degraded": bool(failed or timed_out),
    }
