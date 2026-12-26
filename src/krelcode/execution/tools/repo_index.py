"""Incremental, content-bounded repo-map index.

The index stores only symbol metadata keyed by workspace-relative path and
file identity.  A repeat map call reparses only files whose inode, size,
mtime/ctime or mode changed; deletes are removed from the same workspace scope.
No source body is retained after extraction.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Tuple

from krelcode.core.durable_files import atomic_write_text
from krelcode.core.layout import WorkspaceLayout
from krelcode.core.fsutils import read_text_file_with_snapshot
from .symbols import SOURCE_EXTENSIONS, Symbol, parse_symbols
from .workspace_files import WorkspaceFile, iter_workspace_files

MAX_FILE_BYTES = 1_000_000

#: 落盘快照格式版本；不匹配即丢弃（宁可重解析，也不要读错格式）。
SNAPSHOT_VERSION = 1
#: 快照上限：超过就只保留进程内缓存，避免把巨大工作区的符号表写盘。
MAX_SNAPSHOT_BYTES = 32_000_000


@dataclass(frozen=True)
class IndexFingerprint:
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int
    mode: int

    @classmethod
    def from_stat(cls, value: os.stat_result) -> "IndexFingerprint":
        return cls(
            device=value.st_dev,
            inode=value.st_ino,
            size=value.st_size,
            mtime_ns=value.st_mtime_ns,
            ctime_ns=value.st_ctime_ns,
            mode=stat.S_IMODE(value.st_mode),
        )


@dataclass(frozen=True)
class IndexedFile:
    relative_path: str
    fingerprint: IndexFingerprint
    symbols: Tuple[Symbol, ...]
    backend: str


@dataclass(frozen=True)
class RepoMapSnapshot:
    files: Tuple[IndexedFile, ...]
    parsed_files: int
    reused_files: int
    removed_files: int
    parser_backends: Mapping[str, int]


class RepoMapIndex:
    """Thread-safe symbol cache with an optional on-disk snapshot.

    进程内缓存只对同一次调用有效；CLI 每次启动都从零开始，因此符号快照会落到
    ``WorkspaceLayout.repo_map_index``（``.krelcode/`` 下，只存符号元数据）。
    加载后仍按 ``IndexFingerprint`` 逐文件校验，快照只省掉重复解析、不改变正确性。
    """

    def __init__(self) -> None:
        self._entries: Dict[Tuple[str, str], IndexedFile] = {}
        self._lock = threading.RLock()
        self._loaded_root: str | None = None
        self._saved_digest: str = ""

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._loaded_root = None

    def build(self, base: Path, workspace_root: Path) -> RepoMapSnapshot:
        root = workspace_root.resolve()
        scope = _scope_prefix(base, root)
        parsed = 0
        reused = 0
        seen: set[Tuple[str, str]] = set()
        with self._lock:
            self._load_snapshot(root)
            for entry in iter_source_files(base, root):
                resolved = entry.path
                before = fingerprint_of(entry)
                relative = entry.relative
                key = (str(root), relative)
                cached = self._entries.get(key)
                if cached is not None and cached.fingerprint == before:
                    reused += 1
                    seen.add(key)
                    continue
                try:
                    source, _ = read_text_file_with_snapshot(resolved)
                    after = IndexFingerprint.from_stat(resolved.stat())
                except (OSError, RuntimeError, ValueError):
                    continue
                if after != before:
                    # The path changed between the preflight stat and the
                    # descriptor-verified read. Skip this pass; the next build
                    # reparses the stable replacement instead of associating
                    # old symbols with a new fingerprint.
                    continue
                parsed_symbols = parse_symbols(resolved, source)
                self._entries[key] = IndexedFile(
                    relative_path=relative,
                    fingerprint=after,
                    symbols=parsed_symbols.symbols,
                    backend=parsed_symbols.backend,
                )
                parsed += 1
                seen.add(key)

            stale = [
                key for key in self._entries
                if key[0] == str(root)
                and _under_scope(key[1], scope)
                and key not in seen
            ]
            for key in stale:
                del self._entries[key]

            files = sorted(
                (
                    indexed for (entry_root, _), indexed in self._entries.items()
                    if entry_root == str(root)
                    and _under_scope(indexed.relative_path, scope)
                ),
                key=lambda indexed: indexed.relative_path,
            )
            backend_counts: Dict[str, int] = {}
            for indexed in files:
                backend_counts[indexed.backend] = (
                    backend_counts.get(indexed.backend, 0) + 1)
            self._save_snapshot(root, root_entries=files)
            return RepoMapSnapshot(
                files=tuple(files),
                parsed_files=parsed,
                reused_files=reused,
                removed_files=len(stale),
                parser_backends={key: backend_counts[key] for key in sorted(backend_counts)},
            )


    # -- 落盘快照 ---------------------------------------------------------
    def _load_snapshot(self, root: Path) -> None:
        """把磁盘快照读进内存缓存；任何异常都当作"没有快照"。"""
        if self._loaded_root == str(root):
            return
        self._loaded_root = str(root)
        path = WorkspaceLayout.for_workspace(root).repo_map_index
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, Mapping) or raw.get("version") != SNAPSHOT_VERSION:
            return
        files = raw.get("files")
        if not isinstance(files, list):
            return
        for item in files:
            entry = _entry_from_json(item)
            if entry is not None:
                self._entries[(str(root), entry.relative_path)] = entry

    def _save_snapshot(self, root: Path, *, root_entries: List[IndexedFile]) -> None:
        path = WorkspaceLayout.for_workspace(root).repo_map_index
        payload = {
            "version": SNAPSHOT_VERSION,
            "files": [_entry_to_json(entry) for entry in root_entries],
        }
        try:
            text = json.dumps(
                payload, ensure_ascii=False, separators=(",", ":"))
            if len(text) > MAX_SNAPSHOT_BYTES:
                return
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if digest == self._saved_digest:
                return
            atomic_write_text(path, text)
            self._saved_digest = digest
        except (OSError, ValueError, TypeError):
            # 快照是纯优化：写不进去不应影响检索结果。
            return


def _entry_to_json(entry: IndexedFile) -> dict[str, object]:
    return {
        "path": entry.relative_path,
        "fingerprint": [
            entry.fingerprint.device,
            entry.fingerprint.inode,
            entry.fingerprint.size,
            entry.fingerprint.mtime_ns,
            entry.fingerprint.ctime_ns,
            entry.fingerprint.mode,
        ],
        "backend": entry.backend,
        "symbols": [list(symbol) for symbol in entry.symbols],
    }


def _entry_from_json(item: object) -> IndexedFile | None:
    if not isinstance(item, Mapping):
        return None
    relative = item.get("path")
    raw_fingerprint = item.get("fingerprint")
    raw_symbols = item.get("symbols")
    backend = item.get("backend")
    if (
        not isinstance(relative, str)
        or not isinstance(raw_fingerprint, list)
        or len(raw_fingerprint) != 6
        or not all(isinstance(value, int) for value in raw_fingerprint)
        or not isinstance(raw_symbols, list)
        or not isinstance(backend, str)
    ):
        return None
    symbols: List[Symbol] = []
    for raw in raw_symbols:
        if not isinstance(raw, list) or len(raw) != 3:
            return None
        indent, line, text = raw
        if not isinstance(indent, str) or not isinstance(line, int) or not isinstance(text, str):
            return None
        symbols.append((indent, line, text))
    return IndexedFile(
        relative_path=relative,
        fingerprint=IndexFingerprint(*raw_fingerprint),
        symbols=tuple(symbols),
        backend=backend,
    )


def iter_source_files(
    base: Path,
    workspace_root: Path,
) -> Iterable[WorkspaceFile]:
    """Yield safe source files; contents are read only after cache invalidation."""
    return iter_workspace_files(
        base=base,
        workspace_root=workspace_root,
        suffixes=SOURCE_EXTENSIONS,
        max_bytes=MAX_FILE_BYTES,
    )


def fingerprint_of(entry: WorkspaceFile) -> IndexFingerprint:
    """从遍历结果构造指纹，避免下游再做一次 resolve + stat。"""
    return IndexFingerprint(
        device=entry.device,
        inode=entry.inode,
        size=entry.size,
        mtime_ns=entry.mtime_ns,
        ctime_ns=entry.ctime_ns,
        mode=entry.mode,
    )


def _scope_prefix(base: Path, root: Path) -> str:
    try:
        relative = base.resolve().relative_to(root).as_posix()
    except (OSError, RuntimeError, ValueError):
        return "."
    return "" if relative == "." else relative


def _under_scope(relative: str, scope: str) -> bool:
    if not scope:
        return True
    return relative == scope or relative.startswith(scope + "/")


__all__ = [
    "IndexFingerprint",
    "IndexedFile",
    "MAX_FILE_BYTES",
    "RepoMapIndex",
    "RepoMapSnapshot",
    "fingerprint_of",
    "iter_source_files",
]
