"""Logical workspace views and pluggable storage backend contracts."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence

from .architecture import ResourceRef
from .workspace_layers import WorkspaceLayerRef, WorkspaceSnapshotManifest


class WorkspaceBackendKind(str, Enum):
    LOCAL_FILESYSTEM = "local_filesystem"
    SHARED_FILESYSTEM = "shared_filesystem"
    OBJECT_STORAGE = "object_storage"
    LOCAL_CACHE = "local_cache"


class WorkspaceObjectClass(str, Enum):
    SOURCE = "source"
    CONFIG = "config"
    DEPENDENCY_CACHE = "dependency_cache"
    LARGE_INPUT = "large_input"
    ARTIFACT = "artifact"
    EVIDENCE = "evidence"
    SNAPSHOT_LAYER = "snapshot_layer"
    TEMP = "temp"


class WorkspaceAccessPattern(str, Enum):
    HOT = "hot"
    WARM = "warm"
    COLD = "cold"


class WorkspaceCollaborationScope(str, Enum):
    TASK = "task"
    SESSION = "session"
    PROJECT = "project"
    TENANT = "tenant"
    PLATFORM = "platform"


class WorkspaceRetentionClass(str, Enum):
    EPHEMERAL = "ephemeral"
    TASK = "task"
    PROJECT = "project"
    LONG_TERM = "long_term"
    LEGAL_HOLD = "legal_hold"


@dataclass(frozen=True)
class WorkspaceStorageRequirement:
    object_key: str
    object_class: WorkspaceObjectClass | str
    size_bytes: int = 0
    access_pattern: WorkspaceAccessPattern | str = (
        WorkspaceAccessPattern.WARM)
    collaboration_scope: WorkspaceCollaborationScope | str = (
        WorkspaceCollaborationScope.TASK)
    retention: WorkspaceRetentionClass | str = WorkspaceRetentionClass.TASK
    immutable: bool = False
    cache_required: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "object_key", str(self.object_key or "").strip())
        if not self.object_key:
            raise ValueError("WorkspaceStorageRequirement.object_key 不能为空")
        object.__setattr__(
            self, "object_class", WorkspaceObjectClass(self.object_class))
        object.__setattr__(
            self, "access_pattern",
            WorkspaceAccessPattern(self.access_pattern))
        object.__setattr__(
            self, "collaboration_scope",
            WorkspaceCollaborationScope(self.collaboration_scope),
        )
        object.__setattr__(
            self, "size_bytes", max(0, int(self.size_bytes)))
        object.__setattr__(
            self, "retention",
            WorkspaceRetentionClass(self.retention))
        object.__setattr__(self, "immutable", bool(self.immutable))
        object.__setattr__(
            self, "cache_required", bool(self.cache_required))

    def to_dict(self) -> dict[str, object]:
        return {
            "object_key": self.object_key,
            "object_class": WorkspaceObjectClass(self.object_class).value,
            "size_bytes": self.size_bytes,
            "access_pattern": WorkspaceAccessPattern(
                self.access_pattern).value,
            "collaboration_scope": WorkspaceCollaborationScope(
                self.collaboration_scope).value,
            "retention": WorkspaceRetentionClass(self.retention).value,
            "immutable": self.immutable,
            "cache_required": self.cache_required,
        }


@dataclass(frozen=True)
class WorkspaceStorageDecision:
    backend: WorkspaceBackendKind | str
    reason: str
    cache_required: bool = False
    fallback_backend: WorkspaceBackendKind | str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "backend", WorkspaceBackendKind(self.backend))
        object.__setattr__(self, "reason", str(self.reason or ""))
        if self.fallback_backend is not None:
            object.__setattr__(
                self,
                "fallback_backend",
                WorkspaceBackendKind(self.fallback_backend),
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "backend": WorkspaceBackendKind(self.backend).value,
            "reason": self.reason,
            "cache_required": self.cache_required,
            "fallback_backend": (
                WorkspaceBackendKind(self.fallback_backend).value
                if self.fallback_backend is not None else None
            ),
        }


@dataclass(frozen=True)
class WorkspaceStorageCapabilities:
    backend: WorkspaceBackendKind | str
    supports_range_read: bool = True
    supports_atomic_write: bool = False
    supports_versioning: bool = False
    supports_atomic_delete: bool = False
    supports_shared_concurrent_access: bool = False
    supports_remote_access: bool = False
    supports_directory_semantics: bool = True
    consistency_model: str = "strong"

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "backend", WorkspaceBackendKind(self.backend))
        object.__setattr__(
            self,
            "consistency_model",
            str(self.consistency_model or "strong").strip(),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "backend": WorkspaceBackendKind(self.backend).value,
            "supports_range_read": self.supports_range_read,
            "supports_atomic_write": self.supports_atomic_write,
            "supports_versioning": self.supports_versioning,
            "supports_atomic_delete": self.supports_atomic_delete,
            "supports_shared_concurrent_access": (
                self.supports_shared_concurrent_access),
            "supports_remote_access": self.supports_remote_access,
            "supports_directory_semantics": (
                self.supports_directory_semantics),
            "consistency_model": self.consistency_model,
        }


@dataclass(frozen=True)
class WorkspaceStoragePolicy:
    large_object_threshold_bytes: int = 64 * 1024 * 1024
    hot_cache_threshold: bool = True
    object_artifacts: bool = True
    object_evidence: bool = True
    object_snapshot_layers: bool = True
    shared_dependency_cache: bool = True

    def choose(
        self,
        requirement: WorkspaceStorageRequirement,
        *,
        available: Sequence[WorkspaceBackendKind | str],
        remote_object_storage_enabled: bool = False,
        shared_filesystem_available: bool = False,
    ) -> WorkspaceStorageDecision:
        enabled = {WorkspaceBackendKind(item) for item in available}
        object_class = WorkspaceObjectClass(requirement.object_class)
        collaboration = WorkspaceCollaborationScope(
            requirement.collaboration_scope)
        access = WorkspaceAccessPattern(requirement.access_pattern)
        retention = WorkspaceRetentionClass(requirement.retention)
        cache = self.hot_cache_threshold and access is (
            WorkspaceAccessPattern.HOT)
        durable_retention = retention in {
            WorkspaceRetentionClass.PROJECT,
            WorkspaceRetentionClass.LONG_TERM,
            WorkspaceRetentionClass.LEGAL_HOLD,
        }
        if object_class in {
            WorkspaceObjectClass.SOURCE,
            WorkspaceObjectClass.CONFIG,
            WorkspaceObjectClass.TEMP,
        }:
            backend = (
                WorkspaceBackendKind.SHARED_FILESYSTEM
                if (
                    collaboration in {
                        WorkspaceCollaborationScope.PROJECT,
                        WorkspaceCollaborationScope.TENANT,
                        WorkspaceCollaborationScope.PLATFORM,
                    }
                    and shared_filesystem_available
                    and WorkspaceBackendKind.SHARED_FILESYSTEM in enabled
                )
                else WorkspaceBackendKind.LOCAL_FILESYSTEM
            )
            return WorkspaceStorageDecision(
                backend, "directory source/config/temp content", cache)
        if (
            object_class is WorkspaceObjectClass.DEPENDENCY_CACHE
            and self.shared_dependency_cache
            and shared_filesystem_available
            and WorkspaceBackendKind.SHARED_FILESYSTEM in enabled
        ):
            return WorkspaceStorageDecision(
                WorkspaceBackendKind.SHARED_FILESYSTEM,
                "shared dependency cache",
                True,
            )
        object_reasons: list[str] = []
        if requirement.size_bytes >= self.large_object_threshold_bytes:
            object_reasons.append("large")
        if requirement.immutable:
            object_reasons.append("immutable")
        if durable_retention:
            object_reasons.append("long-retention")
        if (
            object_class is WorkspaceObjectClass.ARTIFACT
            and self.object_artifacts
        ):
            object_reasons.append("artifact")
        if (
            object_class is WorkspaceObjectClass.EVIDENCE
            and self.object_evidence
        ):
            object_reasons.append("evidence")
        if (
            object_class is WorkspaceObjectClass.SNAPSHOT_LAYER
            and self.object_snapshot_layers
        ):
            object_reasons.append("snapshot-layer")
        if object_class is WorkspaceObjectClass.LARGE_INPUT:
            object_reasons.append("large-input")
        wants_object = bool(object_reasons)
        if (
            wants_object
            and remote_object_storage_enabled
            and WorkspaceBackendKind.OBJECT_STORAGE in enabled
        ):
            return WorkspaceStorageDecision(
                WorkspaceBackendKind.OBJECT_STORAGE,
                f"{'+'.join(object_reasons)} object storage",
                cache,
                WorkspaceBackendKind.LOCAL_FILESYSTEM,
            )
        return WorkspaceStorageDecision(
            WorkspaceBackendKind.LOCAL_FILESYSTEM,
            "remote object storage disabled or unavailable",
            cache or access is WorkspaceAccessPattern.HOT,
        )


@dataclass(frozen=True)
class WorkspaceDeploymentProfile:
    remote_object_storage_enabled: bool = False
    shared_filesystem_enabled: bool = False
    object_storage_backend: str = ""
    shared_filesystem_root: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "remote_object_storage_enabled": (
                self.remote_object_storage_enabled),
            "shared_filesystem_enabled": self.shared_filesystem_enabled,
            "object_storage_backend": self.object_storage_backend,
            "shared_filesystem_root": self.shared_filesystem_root,
        }


@dataclass(frozen=True)
class WorkspaceView:
    workspace_id: str
    generation: int
    root_uri: str
    base_layer: WorkspaceLayerRef | None = None
    shared_layers: tuple[WorkspaceLayerRef, ...] = ()
    writable_layer: WorkspaceLayerRef | None = None
    snapshot_manifest: WorkspaceSnapshotManifest | None = None
    materialized_root: str = ""
    cache_policy: str = ""
    backend_capabilities: Mapping[str, object] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "workspace_id", str(self.workspace_id or "").strip())
        if not self.workspace_id:
            raise ValueError("WorkspaceView.workspace_id 不能为空")
        object.__setattr__(
            self, "generation", max(0, int(self.generation)))
        object.__setattr__(
            self, "root_uri", str(self.root_uri or "").strip())
        object.__setattr__(self, "shared_layers", tuple(self.shared_layers))
        object.__setattr__(
            self,
            "backend_capabilities",
            MappingProxyType(dict(self.backend_capabilities)),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "workspace_id": self.workspace_id,
            "generation": self.generation,
            "root_uri": self.root_uri,
            "base_layer": (
                self.base_layer.to_dict()
                if self.base_layer is not None else None),
            "shared_layers": [
                item.to_dict() for item in self.shared_layers
            ],
            "writable_layer": (
                self.writable_layer.to_dict()
                if self.writable_layer is not None else None),
            "snapshot_manifest": (
                self.snapshot_manifest.to_dict()
                if self.snapshot_manifest is not None else None),
            "materialized_root": self.materialized_root,
            "cache_policy": self.cache_policy,
            "backend_capabilities": dict(self.backend_capabilities),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class WorkspaceMaterializationResult:
    workspace_id: str
    root_path: str
    generation: int
    layers_materialized: tuple[str, ...] = ()
    bytes_materialized: int = 0
    cache_hits: int = 0
    duration_ms: float = 0.0
    digest: str = ""
    warnings: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "workspace_id": self.workspace_id,
            "root_path": self.root_path,
            "generation": self.generation,
            "layers_materialized": list(self.layers_materialized),
            "bytes_materialized": self.bytes_materialized,
            "cache_hits": self.cache_hits,
            "duration_ms": self.duration_ms,
            "digest": self.digest,
            "warnings": list(self.warnings),
            "metadata": dict(self.metadata),
        }


class WorkspaceResolverPort(Protocol):
    def resolve(
        self,
        workspace_id: str,
        *,
        generation: int = 0,
    ) -> WorkspaceView: ...


class WorkspaceMaterializerPort(Protocol):
    async def materialize(
        self,
        view: WorkspaceView,
        destination: str,
        *,
        cache: object | None = None,
    ) -> WorkspaceMaterializationResult: ...


class WorkspaceStorageBackendPort(Protocol):
    @property
    def capabilities(self) -> WorkspaceStorageCapabilities: ...

    async def read(self, key: str) -> bytes: ...

    async def write(
        self,
        key: str,
        data: bytes,
        *,
        immutable: bool = False,
    ) -> ResourceRef: ...

    async def delete(self, key: str) -> bool: ...


def workspace_view_digest(view: WorkspaceView) -> str:
    return hashlib.sha256(json.dumps(
        view.to_dict(),
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    ).encode("utf-8")).hexdigest()


__all__ = [
    "WorkspaceAccessPattern",
    "WorkspaceBackendKind",
    "WorkspaceCollaborationScope",
    "WorkspaceDeploymentProfile",
    "WorkspaceMaterializationResult",
    "WorkspaceMaterializerPort",
    "WorkspaceObjectClass",
    "WorkspaceResolverPort",
    "WorkspaceRetentionClass",
    "WorkspaceStorageBackendPort",
    "WorkspaceStorageCapabilities",
    "WorkspaceStorageDecision",
    "WorkspaceStoragePolicy",
    "WorkspaceStorageRequirement",
    "WorkspaceView",
    "workspace_view_digest",
]
