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

from ...contracts.catalog import MetadataVisibility, PolicyRef
from ...contracts.storage_scope import StorageAccessScope, StorageScopeError
from krelcode.contracts.state_objects import (
    RebuildCostClass,
    StateConsistencyClass,
    StateObjectKind,
    StateObjectManifest,
    StateObjectStatus,
    StateScope,
)
from ...contracts.workspace_layers import SharedCacheEntry
from ...core.durable_files import atomic_write_text


class SharedWorkspaceCacheError(RuntimeError):
    pass


class LocalWorkspaceSharedCache:
    def __init__(
        self,
        root: Path,
        *,
        max_bytes: int = 0,
        tenant_quota_bytes: int = 0,
        metrics_store: object | None = None,
        lifecycle_registry: object | None = None,
        state_object_catalog: object | None = None,
        require_scope: bool = False,
    ) -> None:
        self.root = Path(root)
        self.blobs = self.root / "blobs"
        self.entries = self.root / "entries"
        self._lock = threading.RLock()
        self._hits = 0
        self._misses = 0
        self._evictions = 0
        self._contaminations = 0
        self._pollution_rejections = 0
        self.max_bytes = max(0, int(max_bytes))
        self.tenant_quota_bytes = max(0, int(tenant_quota_bytes))
        self.metrics_store = metrics_store
        self.lifecycle_registry = lifecycle_registry
        self.state_object_catalog = state_object_catalog
        self.require_scope = bool(require_scope)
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
        tenant_id: str = "",
        project_id: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> SharedCacheEntry:
        if bool((metadata or {}).get("contains_secret", False)):
            with self._lock:
                self._contaminations += 1
            self._event(
                "contamination",
                tenant_id=str(tenant_id or ""),
                size_bytes=len(bytes(data)),
                metadata={"reason": "contains_secret"},
            )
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
            tenant_id=tenant_id,
            project_id=project_id,
        )
        with self._lock:
            if not self._make_room(
                incoming_bytes=len(payload),
                tenant_id=str(tenant_id or ""),
            ):
                self._pollution_rejections += 1
                self._event(
                    "contamination",
                    tenant_id=str(tenant_id or ""),
                    size_bytes=len(payload),
                    metadata={"reason": "quota_exceeded"},
                )
                raise SharedWorkspaceCacheError(
                    "Shared Cache 容量或租户配额不足")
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
                tenant_id=str(tenant_id or ""),
                project_id=str(project_id or ""),
                created_at=time.time(),
                last_accessed_at=time.time(),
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
            self._event(
                "recorded",
                tenant_id=str(tenant_id or ""),
                size_bytes=len(payload),
                metadata={"cache_key": cache_key},
            )
            self._register_lifecycle(entry)
            self._register_catalog(entry)
            return entry

    def get(
        self,
        cache_key: str,
        *,
        scope: StorageAccessScope | None = None,
    ) -> SharedCacheEntry | None:
        if self.require_scope and (
            scope is None
            or not scope.tenant_id
            or not scope.project_id
        ):
            raise StorageScopeError(
                "企业 Shared Cache 读取缺少 tenant/project 作用域")
        if scope is not None:
            scope.validate()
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
        if scope is not None and not _scope_allows_entry(raw, scope):
            with self._lock:
                self._misses += 1
            return None
        metadata = raw.get("metadata")
        blob = Path(str(raw.get("path") or ""))
        if not blob.is_file():
            return None
        actual = hashlib.sha256(blob.read_bytes()).hexdigest()
        expected = str(raw.get("digest") or "")
        if expected and actual != expected:
            with self._lock:
                self._contaminations += 1
            self._event(
                "contamination",
                tenant_id=str(raw.get("tenant_id") or ""),
                size_bytes=int(str(raw.get("size_bytes") or 0)),
                metadata={"cache_key": cache_key, "reason": "digest_mismatch"},
            )
            raise SharedWorkspaceCacheError(
                f"Shared Cache Digest 不匹配: {cache_key}")
        now = time.time()
        accessed_at = float(str(raw.get("last_accessed_at") or 0.0))
        updated_raw = {
            **dict(raw),
            "last_accessed_at": max(accessed_at, now),
        }
        atomic_write_text(
            path,
            json.dumps(
                updated_raw,
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ) + "\n",
        )
        with self._lock:
            self._hits += 1
        entry = SharedCacheEntry(
            cache_key=str(raw.get("cache_key") or cache_key),
            digest=expected,
            path=str(blob),
            size_bytes=int(str(raw.get("size_bytes") or 0)),
            version=str(raw.get("version") or ""),
            platform=str(raw.get("platform") or ""),
            architecture=str(raw.get("architecture") or ""),
            tenant_id=str(raw.get("tenant_id") or ""),
            project_id=str(raw.get("project_id") or ""),
            created_at=float(str(raw.get("created_at") or 0.0)),
            last_accessed_at=max(accessed_at, now),
            metadata=(
                dict(metadata)
                if isinstance(metadata, Mapping) else {}
            ),
        )
        self._record_catalog_access(entry)
        return entry

    def get_by_digest(
        self,
        digest: str,
        *,
        scope: StorageAccessScope | None = None,
    ) -> SharedCacheEntry | None:
        if self.require_scope and (
            scope is None
            or not scope.tenant_id
            or not scope.project_id
        ):
            raise StorageScopeError(
                "企业 Shared Cache 读取缺少 tenant/project 作用域")
        if scope is not None:
            scope.validate()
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
            ) == wanted and (
                scope is None or _scope_allows_entry(raw, scope)
            ):
                return self.get(
                    str(raw.get("cache_key") or ""),
                    scope=scope,
                )
        with self._lock:
            self._misses += 1
        return None

    def get_or_fetch(
        self,
        *,
        digest: str,
        loader: object,
        metadata: Mapping[str, object] | None = None,
        scope: StorageAccessScope | None = None,
    ) -> SharedCacheEntry:
        cached = self.get_by_digest(digest, scope=scope)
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
            tenant_id=str((metadata or {}).get("tenant_id") or ""),
            project_id=str((metadata or {}).get("project_id") or ""),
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
            entries = self._entry_values()
            usage = sum(item.size_bytes for item in entries)
            tenant_usage: dict[str, int] = {}
            for item in entries:
                tenant_usage[item.tenant_id] = (
                    tenant_usage.get(item.tenant_id, 0)
                    + item.size_bytes
                )
            return {
                "shared_cache_hits": float(self._hits),
                "shared_cache_misses": float(self._misses),
                "shared_layer_hit_rate": (
                    self._hits / total if total else 0.0),
                "shared_cache_entries": float(len(entries)),
                "shared_cache_usage_bytes": float(usage),
                "shared_cache_max_bytes": float(self.max_bytes),
                "shared_cache_evictions": float(self._evictions),
                "shared_cache_contaminations": float(self._contaminations),
                "shared_cache_pollution_rejections": float(
                    self._pollution_rejections),
                "shared_cache_tenant_usage_bytes": float(
                    max(tenant_usage.values(), default=0)),
            }

    def evict(
        self,
        *,
        tenant_id: str = "",
        target_bytes: int = 0,
    ) -> tuple[str, ...]:
        with self._lock:
            entries = self._entry_values()
            if tenant_id:
                entries = [
                    item for item in entries if item.tenant_id == tenant_id]
            entries.sort(key=lambda item: (
                item.last_accessed_at or item.created_at, item.cache_key))
            usage = sum(item.size_bytes for item in entries)
            evicted: list[str] = []
            for entry in entries:
                if usage <= max(0, int(target_bytes)):
                    break
                if self._evict_entry(entry):
                    evicted.append(entry.cache_key)
                    usage -= entry.size_bytes
            return tuple(evicted)

    def delete_entry(self, cache_key: str) -> bool:
        with self._lock:
            for item in self._entry_values():
                if item.cache_key == str(cache_key or ""):
                    return self._evict_entry(item)
        return False

    def register_catalog_entries(self) -> int:
        count = 0
        for entry in self._entry_values():
            self._register_catalog(entry)
            count += 1
        return count

    def _make_room(self, *, incoming_bytes: int, tenant_id: str) -> bool:
        if self.max_bytes and incoming_bytes > self.max_bytes:
            return False
        if (
            self.tenant_quota_bytes
            and incoming_bytes > self.tenant_quota_bytes
        ):
            return False
        entries = self._entry_values()
        usage = sum(item.size_bytes for item in entries)
        tenant_usage = sum(
            item.size_bytes for item in entries
            if item.tenant_id == tenant_id
        )
        if self.max_bytes and usage + incoming_bytes > self.max_bytes:
            entries.sort(key=lambda item: (
                item.last_accessed_at or item.created_at, item.cache_key))
            for entry in entries:
                if usage + incoming_bytes <= self.max_bytes:
                    break
                if self._evict_entry(entry):
                    usage -= entry.size_bytes
                    if entry.tenant_id == tenant_id:
                        tenant_usage -= entry.size_bytes
        if (
            self.tenant_quota_bytes
            and tenant_usage + incoming_bytes > self.tenant_quota_bytes
        ):
            tenant_entries = sorted(
                (
                    item for item in entries
                    if item.tenant_id == tenant_id
                ),
                key=lambda item: (
                    item.last_accessed_at or item.created_at,
                    item.cache_key,
                ),
            )
            for entry in tenant_entries:
                if (
                    tenant_usage + incoming_bytes
                    <= self.tenant_quota_bytes
                ):
                    break
                if self._evict_entry(entry):
                    tenant_usage -= entry.size_bytes
        if self.max_bytes and usage + incoming_bytes > self.max_bytes:
            return False
        if (
            self.tenant_quota_bytes
            and tenant_usage + incoming_bytes > self.tenant_quota_bytes
        ):
            return False
        return True

    def _entry_values(self) -> list[SharedCacheEntry]:
        entries: list[SharedCacheEntry] = []
        for path in self.entries.glob("*.json"):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(raw, Mapping):
                continue
            entries.append(SharedCacheEntry(
                cache_key=str(raw.get("cache_key") or path.stem),
                digest=str(raw.get("digest") or ""),
                path=str(raw.get("path") or ""),
                size_bytes=int(str(raw.get("size_bytes") or 0)),
                version=str(raw.get("version") or ""),
                platform=str(raw.get("platform") or ""),
                architecture=str(raw.get("architecture") or ""),
                tenant_id=str(raw.get("tenant_id") or ""),
                project_id=str(raw.get("project_id") or ""),
                created_at=float(str(raw.get("created_at") or 0.0)),
                last_accessed_at=float(str(
                    raw.get("last_accessed_at") or 0.0)),
                metadata=(
                    dict(raw["metadata"])
                    if isinstance(raw.get("metadata"), Mapping) else {}
                ),
            ))
        return entries

    def _evict_entry(self, entry: SharedCacheEntry) -> bool:
        try:
            (self.entries / f"{_safe_key(entry.cache_key)}.json").unlink()
        except FileNotFoundError:
            return False
        if entry.digest and not any(
            item.digest == entry.digest
            for item in self._entry_values()
        ):
            try:
                (self.blobs / entry.digest).unlink()
            except FileNotFoundError:
                pass
        self._evictions += 1
        self._mark_lifecycle_deleted(entry.cache_key)
        self._mark_catalog_stale(entry.cache_key)
        self._event(
            "cache_eviction",
            tenant_id=entry.tenant_id,
            size_bytes=entry.size_bytes,
            metadata={
                "cache_key": entry.cache_key,
                "tenant_id": entry.tenant_id,
            },
        )
        return True

    def _event(
        self,
        event_type: str,
        *,
        tenant_id: str = "",
        size_bytes: int = 0,
        metadata: Mapping[str, object] | None = None,
    ) -> None:
        recorder = getattr(self.metrics_store, "record", None)
        if not callable(recorder):
            return
        try:
            from ...contracts.storage_lifecycle import (
                StorageLifecycleEvent,
                StorageObjectKind,
            )

            recorder(StorageLifecycleEvent(
                event_type=event_type,
                object_kind=StorageObjectKind.CACHE,
                tenant_id=tenant_id,
                size_bytes=size_bytes,
                metadata=dict(metadata or {}),
            ))
        except Exception:
            pass

    def _register_lifecycle(self, entry: SharedCacheEntry) -> None:
        register = getattr(self.lifecycle_registry, "put", None)
        if not callable(register):
            return
        try:
            from ...contracts.storage_lifecycle import (
                StorageLifecycleRecord,
                StorageLifecycleStatus,
                StorageObjectKind,
                StorageRetentionClass,
                StorageScope,
                StorageTemperature,
            )

            register(StorageLifecycleRecord(
                object_id=entry.cache_key,
                object_kind=StorageObjectKind.CACHE,
                scope=StorageScope(
                    tenant_id=entry.tenant_id,
                    project_id=entry.project_id,
                ),
                digest=entry.digest,
                physical_backend="shared-cache",
                location=entry.path,
                size_bytes=entry.size_bytes,
                created_at=entry.created_at,
                updated_at=entry.last_accessed_at or entry.created_at,
                last_accessed_at=entry.last_accessed_at,
                retention_class=StorageRetentionClass.TASK,
                temperature=StorageTemperature.HOT,
                status=StorageLifecycleStatus.ACTIVE,
            ))
        except Exception:
            pass

    def _register_catalog(self, entry: SharedCacheEntry) -> None:
        put = getattr(self.state_object_catalog, "put", None)
        if not callable(put):
            return
        metadata = dict(entry.metadata)
        put(StateObjectManifest(
            object_id=entry.cache_key,
            object_kind=StateObjectKind.REPO_MAP_CACHE,
            scope=StateScope.PROJECT,
            tenant_id=entry.tenant_id,
            principal_id=str(metadata.get("principal_id") or ""),
            project_id=entry.project_id,
            workspace_id=str(metadata.get("workspace_id") or ""),
            agent_id=str(metadata.get("agent_id") or ""),
            execution_id=str(metadata.get("execution_id") or ""),
            task_id=str(metadata.get("task_id") or ""),
            owner=str(metadata.get("principal_id") or ""),
            source=f"shared-cache:{entry.cache_key}",
            source_system="shared-cache",
            version=entry.version,
            digest=entry.digest,
            size_bytes=entry.size_bytes,
            rebuildable=True,
            rebuild_cost_class=RebuildCostClass.CHEAP,
            retention_rule_id="cache:content-addressed",
            status=StateObjectStatus.ACTIVE,
            consistency_class=StateConsistencyClass.EVENTUAL_SEARCH,
            physical_backend="shared_cache",
            policy_ref=PolicyRef(
                policy_id="shared-cache-default",
                visibility=MetadataVisibility.PROJECT,
            ),
            created_at=entry.created_at,
            last_used_at=entry.last_accessed_at,
            metadata={
                "cache_key": entry.cache_key,
                "tool": metadata.get("tool", ""),
                "platform": entry.platform,
                "architecture": entry.architecture,
            },
        ))

    def _record_catalog_access(self, entry: SharedCacheEntry) -> None:
        record_access = getattr(
            self.state_object_catalog, "record_access", None)
        if not callable(record_access):
            return
        metadata = entry.metadata
        try:
            record_access(
                entry.cache_key,
                principal_id=str(metadata.get("principal_id") or ""),
                workspace_id=str(metadata.get("workspace_id") or ""),
                agent_id=str(metadata.get("agent_id") or ""),
                task_id=str(metadata.get("task_id") or ""),
                execution_id=str(metadata.get("execution_id") or ""),
                at=entry.last_accessed_at,
            )
        except KeyError:
            pass

    def _mark_catalog_stale(self, cache_key: str) -> None:
        mark_stale = getattr(
            self.state_object_catalog, "mark_derived_stale", None)
        if not callable(mark_stale):
            return
        try:
            mark_stale(cache_key)
        except KeyError:
            pass

    def _mark_lifecycle_deleted(self, cache_key: str) -> None:
        get = getattr(self.lifecycle_registry, "get", None)
        register = getattr(self.lifecycle_registry, "put", None)
        if not callable(get) or not callable(register):
            return
        try:
            from dataclasses import replace
            from ...contracts.storage_lifecycle import (
                StorageLifecycleStatus,
                StorageTemperature,
            )

            current = get(cache_key)
            if current is not None:
                register(replace(
                    current,
                    status=StorageLifecycleStatus.DELETED,
                    temperature=StorageTemperature.ARCHIVED,
                ))
        except Exception:
            pass


def build_shared_cache_key(
    *,
    tool: str,
    version: str,
    platform: str,
    architecture: str,
    digest: str,
    tenant_id: str = "",
    project_id: str = "",
) -> str:
    raw = "\0".join((
        str(tool or "").strip().lower(),
        str(version or "").strip(),
        str(platform or "").strip().lower(),
        str(architecture or "").strip().lower(),
        str(digest or "").strip().lower(),
        str(tenant_id or "").strip(),
        str(project_id or "").strip(),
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


def _scope_allows_entry(
    entry: Mapping[str, object],
    scope: StorageAccessScope,
) -> bool:
    metadata = entry.get("metadata")
    values = metadata if isinstance(metadata, Mapping) else {}
    return scope.allows({
        "tenant_id": entry.get("tenant_id", ""),
        "organization_id": values.get("organization_id", ""),
        "project_id": entry.get("project_id", ""),
        "principal_id": values.get("principal_id", ""),
        "workspace_id": values.get("workspace_id", ""),
        "agent_id": values.get("agent_id", ""),
        "session_id": values.get("session_id", ""),
        "task_id": values.get("task_id", ""),
        "execution_id": values.get("execution_id", ""),
    })


__all__ = [
    "LocalWorkspaceSharedCache",
    "SharedWorkspaceCacheError",
    "build_shared_cache_key",
]
