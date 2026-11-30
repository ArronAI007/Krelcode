"""Read-only shared workspace cache backed by content-addressed blobs."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Mapping

from ...contracts.workspace_layers import SharedCacheEntry
from ...core.durable_files import atomic_write_text


class SharedWorkspaceCacheError(RuntimeError):
    pass


class LocalWorkspaceSharedCache:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.blobs = self.root / "blobs"
        self.entries = self.root / "entries"
        self._lock = threading.RLock()
        self._hits = 0
        self._misses = 0
        self.blobs.mkdir(parents=True, exist_ok=True)
        self.entries.mkdir(parents=True, exist_ok=True)

    def put(
        self,
        *,
        tool: str,
        version: str,
        platform: str,
        architecture: str,
        data: bytes,
        metadata: Mapping[str, object] | None = None,
    ) -> SharedCacheEntry:
        if bool((metadata or {}).get("contains_secret", False)):
            raise SharedWorkspaceCacheError(
                "Shared Cache 不允许保存 Secret")
        payload = bytes(data)
        digest = hashlib.sha256(payload).hexdigest()
        cache_key = build_shared_cache_key(
            tool=tool,
            version=version,
            platform=platform,
            architecture=architecture,
            digest=digest,
        )
        with self._lock:
            blob = self.blobs / digest
            if not blob.is_file():
                self.blobs.mkdir(parents=True, exist_ok=True)
                temporary = blob.with_suffix(".tmp")
                with temporary.open("wb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                temporary.replace(blob)
            entry = SharedCacheEntry(
                cache_key=cache_key,
                digest=digest,
                path=str(blob),
                size_bytes=len(payload),
                version=str(version or ""),
                platform=str(platform or ""),
                architecture=str(architecture or ""),
                created_at=time.time(),
                metadata={
                    **dict(metadata or {}),
                    "tool": str(tool or ""),
                    "read_only": True,
                },
            )
            atomic_write_text(
                self.entries / f"{cache_key}.json",
                json.dumps(
                    entry.to_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ) + "\n",
            )
            return entry

    def get(
        self,
        cache_key: str,
    ) -> SharedCacheEntry | None:
        path = self.entries / f"{_safe_key(cache_key)}.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            with self._lock:
                self._misses += 1
            return None
        except (OSError, json.JSONDecodeError) as exc:
            raise SharedWorkspaceCacheError(
                f"Shared Cache 读取失败: {exc}") from exc
        if not isinstance(raw, Mapping):
            return None
        metadata = raw.get("metadata")
        blob = Path(str(raw.get("path") or ""))
        if not blob.is_file():
            return None
        actual = hashlib.sha256(blob.read_bytes()).hexdigest()
        expected = str(raw.get("digest") or "")
        if expected and actual != expected:
            raise SharedWorkspaceCacheError(
                f"Shared Cache Digest 不匹配: {cache_key}")
        with self._lock:
            self._hits += 1
        return SharedCacheEntry(
            cache_key=str(raw.get("cache_key") or cache_key),
            digest=expected,
            path=str(blob),
            size_bytes=int(str(raw.get("size_bytes") or 0)),
            version=str(raw.get("version") or ""),
            platform=str(raw.get("platform") or ""),
            architecture=str(raw.get("architecture") or ""),
            created_at=float(str(raw.get("created_at") or 0.0)),
            metadata=(
                dict(metadata)
                if isinstance(metadata, Mapping) else {}
            ),
        )

    def get_by_digest(self, digest: str) -> SharedCacheEntry | None:
        wanted = str(digest or "")
        if not wanted or not self.entries.is_dir():
            return None
        for path in self.entries.glob("*.json"):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(raw, Mapping) and str(
                raw.get("digest") or ""
            ) == wanted:
                return self.get(str(raw.get("cache_key") or ""))
        with self._lock:
            self._misses += 1
        return None

    def get_or_fetch(
        self,
        *,
        digest: str,
        loader: object,
        metadata: Mapping[str, object] | None = None,
    ) -> SharedCacheEntry:
        cached = self.get_by_digest(digest)
        if cached is not None:
            return cached
        if not callable(loader):
            raise SharedWorkspaceCacheError(
                "Shared Cache loader 不可调用")
        data = loader()
        if not isinstance(data, bytes):
            raise SharedWorkspaceCacheError(
                "Shared Cache loader 必须返回 bytes")
        actual = hashlib.sha256(data).hexdigest()
        if str(digest or "") and actual != str(digest):
            raise SharedWorkspaceCacheError(
                "Shared Cache 加载内容 Digest 不匹配")
        return self.put(
            tool="workspace-object",
            version=str((metadata or {}).get("version") or ""),
            platform=str((metadata or {}).get("platform") or ""),
            architecture=str((metadata or {}).get("architecture") or ""),
            data=data,
            metadata=metadata,
        )

    def materialize_read_only(
        self,
        cache_key: str,
        target: Path,
    ) -> Path:
        entry = self.get(cache_key)
        if entry is None:
            raise KeyError(f"Shared Cache 未命中: {cache_key}")
        destination = Path(target)
        if destination.exists():
            raise FileExistsError(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(entry.path, destination)
        os.chmod(destination, 0o444)
        return destination

    def metrics(self) -> dict[str, float]:
        with self._lock:
            total = self._hits + self._misses
            return {
                "shared_cache_hits": float(self._hits),
                "shared_cache_misses": float(self._misses),
                "shared_layer_hit_rate": (
                    self._hits / total if total else 0.0),
            }


def build_shared_cache_key(
    *,
    tool: str,
    version: str,
    platform: str,
    architecture: str,
    digest: str,
) -> str:
    raw = "\0".join((
        str(tool or "").strip().lower(),
        str(version or "").strip(),
        str(platform or "").strip().lower(),
        str(architecture or "").strip().lower(),
        str(digest or "").strip().lower(),
    ))
    return "cache-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _safe_key(value: str) -> str:
    text = str(value or "")
    if not text or any(
        char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        "0123456789-_"
        for char in text
    ):
        raise SharedWorkspaceCacheError("非法 Shared Cache Key")
    return text


__all__ = [
    "LocalWorkspaceSharedCache",
    "SharedWorkspaceCacheError",
    "build_shared_cache_key",
]
