"""Workspace base/shared/writable layers and snapshot manifests."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping


class WorkspaceLayerType(str, Enum):
    BASE = "base"
    SHARED = "shared"
    WRITABLE = "writable"


class WorkspaceCopyStrategy(str, Enum):
    COPY = "copy"
    REFLINK = "reflink"
    GIT_WORKTREE = "git_worktree"
    OVERLAY = "overlay"
    REFERENCE = "reference"


@dataclass(frozen=True)
class WorkspaceBackendCapabilities:
    backend: str
    supports_reflink: bool = False
    supports_overlay_mount: bool = False
    supports_git_worktree: bool = False
    supports_readonly_shared_layer: bool = True
    supported_platforms: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "backend", str(self.backend or "").strip())
        if not self.backend:
            raise ValueError("WorkspaceBackendCapabilities.backend 不能为空")
        object.__setattr__(
            self,
            "supported_platforms",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.supported_platforms
                if str(item).strip()
            )),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "backend": self.backend,
            "supports_reflink": self.supports_reflink,
            "supports_overlay_mount": self.supports_overlay_mount,
            "supports_git_worktree": self.supports_git_worktree,
            "supports_readonly_shared_layer": (
                self.supports_readonly_shared_layer),
            "supported_platforms": list(self.supported_platforms),
        }


@dataclass(frozen=True)
class WorkspaceLayerRef:
    layer_id: str
    layer_type: WorkspaceLayerType | str
    backend: str
    uri: str = ""
    version: str = ""
    digest: str = ""
    read_only: bool = True
    parent_layer_id: str = ""
    object_count: int = 0
    size_bytes: int = 0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "layer_id", "backend", "uri", "version", "digest",
            "parent_layer_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.layer_id or not self.backend:
            raise ValueError("WorkspaceLayerRef 缺少 layer_id/backend")
        object.__setattr__(
            self, "layer_type", WorkspaceLayerType(self.layer_type))
        object.__setattr__(self, "read_only", bool(self.read_only))
        object.__setattr__(
            self, "object_count", max(0, int(self.object_count)))
        object.__setattr__(
            self, "size_bytes", max(0, int(self.size_bytes)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "layer_id": self.layer_id,
            "layer_type": WorkspaceLayerType(self.layer_type).value,
            "backend": self.backend,
            "uri": self.uri,
            "version": self.version,
            "digest": self.digest,
            "read_only": self.read_only,
            "parent_layer_id": self.parent_layer_id,
            "object_count": self.object_count,
            "size_bytes": self.size_bytes,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "WorkspaceLayerRef":
        metadata = raw.get("metadata")
        return cls(
            layer_id=str(raw.get("layer_id") or ""),
            layer_type=str(raw.get("layer_type") or "writable"),
            backend=str(raw.get("backend") or ""),
            uri=str(raw.get("uri") or ""),
            version=str(raw.get("version") or ""),
            digest=str(raw.get("digest") or ""),
            read_only=bool(raw.get("read_only", True)),
            parent_layer_id=str(raw.get("parent_layer_id") or ""),
            object_count=int(str(raw.get("object_count") or 0)),
            size_bytes=int(str(raw.get("size_bytes") or 0)),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
        )


@dataclass(frozen=True)
class WorkspaceSnapshotManifest:
    snapshot_id: str
    base_layer: WorkspaceLayerRef
    writable_layer: WorkspaceLayerRef
    shared_layers: tuple[WorkspaceLayerRef, ...] = ()
    parent_snapshot_id: str = ""
    workspace_manifest_digest: str = ""
    dependency_snapshot: Mapping[str, object] = field(default_factory=dict)
    environment_contract_digest: str = ""
    backend_capabilities: WorkspaceBackendCapabilities | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "snapshot_id", "parent_snapshot_id",
            "workspace_manifest_digest", "environment_contract_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.snapshot_id:
            raise ValueError("WorkspaceSnapshotManifest.snapshot_id 不能为空")
        if self.base_layer.layer_type is not WorkspaceLayerType.BASE:
            raise ValueError("base_layer 类型错误")
        if self.writable_layer.layer_type is not WorkspaceLayerType.WRITABLE:
            raise ValueError("writable_layer 类型错误")
        object.__setattr__(
            self, "shared_layers", tuple(self.shared_layers))
        object.__setattr__(
            self,
            "dependency_snapshot",
            MappingProxyType(dict(self.dependency_snapshot)),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(
            self.to_dict(include_digest=False),
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")).hexdigest()

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        payload: dict[str, object] = {
            "snapshot_id": self.snapshot_id,
            "base_layer": self.base_layer.to_dict(),
            "shared_layers": [item.to_dict() for item in self.shared_layers],
            "writable_layer": self.writable_layer.to_dict(),
            "parent_snapshot_id": self.parent_snapshot_id,
            "workspace_manifest_digest": self.workspace_manifest_digest,
            "dependency_snapshot": dict(self.dependency_snapshot),
            "environment_contract_digest": self.environment_contract_digest,
            "backend_capabilities": (
                self.backend_capabilities.to_dict()
                if self.backend_capabilities is not None else None),
            "metadata": dict(self.metadata),
        }
        if include_digest:
            payload["manifest_digest"] = self.digest
        return payload

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
    ) -> "WorkspaceSnapshotManifest":
        base = raw.get("base_layer")
        writable = raw.get("writable_layer")
        shared = raw.get("shared_layers")
        dependency = raw.get("dependency_snapshot")
        capabilities = raw.get("backend_capabilities")
        metadata = raw.get("metadata")
        if not isinstance(base, Mapping) or not isinstance(
            writable, Mapping
        ):
            raise ValueError("Snapshot Manifest 缺少 base/writable layer")
        raw_supported_platforms = (
            capabilities.get("supported_platforms")
            if isinstance(capabilities, Mapping) else None
        )
        return cls(
            snapshot_id=str(raw.get("snapshot_id") or ""),
            base_layer=WorkspaceLayerRef.from_mapping(base),
            shared_layers=tuple(
                WorkspaceLayerRef.from_mapping(item)
                for item in (shared if isinstance(shared, list) else ())
                if isinstance(item, Mapping)
            ),
            writable_layer=WorkspaceLayerRef.from_mapping(writable),
            parent_snapshot_id=str(
                raw.get("parent_snapshot_id") or ""),
            workspace_manifest_digest=str(
                raw.get("workspace_manifest_digest") or ""),
            dependency_snapshot=(
                dict(dependency)
                if isinstance(dependency, Mapping) else {}),
            environment_contract_digest=str(
                raw.get("environment_contract_digest") or ""),
            backend_capabilities=(
                WorkspaceBackendCapabilities(
                    backend=str(capabilities.get("backend") or ""),
                    supports_reflink=bool(
                        capabilities.get("supports_reflink", False)),
                    supports_overlay_mount=bool(
                        capabilities.get("supports_overlay_mount", False)),
                    supports_git_worktree=bool(
                        capabilities.get("supports_git_worktree", False)),
                    supports_readonly_shared_layer=bool(
                        capabilities.get(
                            "supports_readonly_shared_layer", True)),
                    supported_platforms=tuple(
                        str(item) for item in (
                            raw_supported_platforms
                            if isinstance(raw_supported_platforms, list)
                            else ()
                        )
                    ),
                )
                if isinstance(capabilities, Mapping) else None
            ),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
        )


@dataclass(frozen=True)
class WorkspaceStorageMetrics:
    snapshot_prepare_ms: float = 0.0
    snapshot_copy_bytes: int = 0
    snapshot_cow_reused_bytes: int = 0
    snapshot_write_amplification: float = 0.0
    restore_prepare_ms: float = 0.0
    restore_copy_bytes: int = 0
    mount_ms: float = 0.0
    fork_prepare_ms: float = 0.0
    fork_copy_bytes: int = 0
    fork_validation_failures: int = 0
    shared_layer_hit_rate: float = 0.0
    workspace_restore_integrity_failures: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "snapshot_prepare_ms": self.snapshot_prepare_ms,
            "snapshot_copy_bytes": self.snapshot_copy_bytes,
            "snapshot_cow_reused_bytes": self.snapshot_cow_reused_bytes,
            "snapshot_write_amplification": (
                self.snapshot_write_amplification),
            "restore_prepare_ms": self.restore_prepare_ms,
            "restore_copy_bytes": self.restore_copy_bytes,
            "mount_ms": self.mount_ms,
            "fork_prepare_ms": self.fork_prepare_ms,
            "fork_copy_bytes": self.fork_copy_bytes,
            "fork_validation_failures": self.fork_validation_failures,
            "shared_layer_hit_rate": self.shared_layer_hit_rate,
            "workspace_restore_integrity_failures": (
                self.workspace_restore_integrity_failures),
        }


@dataclass(frozen=True)
class SharedCacheEntry:
    cache_key: str
    digest: str
    path: str
    size_bytes: int = 0
    version: str = ""
    platform: str = ""
    architecture: str = ""
    tenant_id: str = ""
    project_id: str = ""
    created_at: float = 0.0
    last_accessed_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "cache_key": self.cache_key,
            "digest": self.digest,
            "path": self.path,
            "size_bytes": self.size_bytes,
            "version": self.version,
            "platform": self.platform,
            "architecture": self.architecture,
            "tenant_id": self.tenant_id,
            "project_id": self.project_id,
            "created_at": self.created_at,
            "last_accessed_at": self.last_accessed_at,
            "metadata": dict(self.metadata),
        }


__all__ = [
    "SharedCacheEntry",
    "WorkspaceBackendCapabilities",
    "WorkspaceCopyStrategy",
    "WorkspaceLayerRef",
    "WorkspaceLayerType",
    "WorkspaceSnapshotManifest",
    "WorkspaceStorageMetrics",
]
