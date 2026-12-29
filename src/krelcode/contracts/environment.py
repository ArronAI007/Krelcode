"""Environment lifecycle, capabilities and compatibility contracts."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Protocol, Sequence

from .environment_models import (
    CleanupMode,
    CleanupPolicy,
    EnvironmentAuditPolicy,
    EnvironmentContract,
    EnvironmentImage,
    EnvironmentIsolation,
    EnvironmentKind,
    EnvironmentResourceLimits,
    EnvironmentState,
    EnvironmentWorkspacePolicy,
    FilesystemMount,
    MountMode,
    NetworkMode,
    NetworkPolicy,
    PackageRequirement,
    PersistenceMode,
    PersistencePolicy,
    SecretDelivery,
    SecretReference,
)
from .storage_lifecycle import StorageRetentionClass


@dataclass(frozen=True)
class EnvironmentCapabilities:
    backend: str
    kind: EnvironmentKind | str
    isolation: EnvironmentIsolation | str = EnvironmentIsolation.STATIC
    filesystem_isolation: bool = False
    network_isolation: bool = False
    domain_egress_control: bool = False
    supports_snapshots: bool = False
    supports_isolated_workspace: bool = False
    supports_secret_broker: bool = False
    supports_gpu: bool = False
    supports_mounts: bool = False
    supports_packages: bool = False
    supports_browser: bool = False
    supports_desktop: bool = False
    supports_agent_in_sandbox: bool = False
    supports_pooling: bool = False
    supported_os: tuple[str, ...] = ()
    supported_architectures: tuple[str, ...] = ()
    resource_limits: EnvironmentResourceLimits = field(
        default_factory=EnvironmentResourceLimits)
    metadata: Mapping[str, object] = field(default_factory=dict)
    supports_code_execution: bool = False
    supports_persistent_kernel: bool = False
    supports_process_pause: bool = False
    supports_memory_snapshot: bool = False
    supports_filesystem_snapshot: bool = False
    supports_service_resume: bool = False
    supports_port_resume: bool = False
    supports_credential_rebind: bool = False
    supports_reflink: bool = False
    supports_overlay_mount: bool = False
    supports_git_worktree: bool = False
    supports_readonly_shared_layer: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "backend", str(self.backend or "static"))
        object.__setattr__(self, "kind", EnvironmentKind(self.kind))
        object.__setattr__(self, "isolation", EnvironmentIsolation(self.isolation))
        object.__setattr__(
            self, "supported_os", _strings(self.supported_os))
        object.__setattr__(
            self,
            "supported_architectures",
            _strings(self.supported_architectures),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "backend": self.backend,
            "kind": EnvironmentKind(self.kind).value,
            "isolation": EnvironmentIsolation(self.isolation).value,
            "filesystem_isolation": self.filesystem_isolation,
            "network_isolation": self.network_isolation,
            "domain_egress_control": self.domain_egress_control,
            "supports_snapshots": self.supports_snapshots,
            "supports_isolated_workspace": self.supports_isolated_workspace,
            "supports_secret_broker": self.supports_secret_broker,
            "supports_gpu": self.supports_gpu,
            "supports_mounts": self.supports_mounts,
            "supports_packages": self.supports_packages,
            "supports_browser": self.supports_browser,
            "supports_desktop": self.supports_desktop,
            "supports_code_execution": self.supports_code_execution,
            "supports_persistent_kernel": self.supports_persistent_kernel,
            "supports_process_pause": self.supports_process_pause,
            "supports_memory_snapshot": self.supports_memory_snapshot,
            "supports_filesystem_snapshot": (
                self.supports_filesystem_snapshot),
            "supports_service_resume": self.supports_service_resume,
            "supports_port_resume": self.supports_port_resume,
            "supports_credential_rebind": (
                self.supports_credential_rebind),
            "supports_reflink": self.supports_reflink,
            "supports_overlay_mount": self.supports_overlay_mount,
            "supports_git_worktree": self.supports_git_worktree,
            "supports_readonly_shared_layer": (
                self.supports_readonly_shared_layer),
            "supports_agent_in_sandbox": self.supports_agent_in_sandbox,
            "supports_pooling": self.supports_pooling,
            "supported_os": list(self.supported_os),
            "supported_architectures": list(self.supported_architectures),
            "resource_limits": self.resource_limits.to_dict(),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class EnvironmentCompatibility:
    allowed: bool
    capabilities: EnvironmentCapabilities
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed", bool(self.allowed))
        object.__setattr__(self, "errors", _strings(self.errors))
        object.__setattr__(self, "warnings", _strings(self.warnings))

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "capabilities": self.capabilities.to_dict(),
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class EnvironmentSnapshotRef:
    snapshot_id: str
    environment_id: str
    contract_digest: str
    backend: str
    workspace_digest: str = ""
    image_digest: str = ""
    path: str = ""
    purpose: str = ""
    created_by: str = ""
    parent_snapshot_id: str = ""
    size_bytes: int = 0
    object_count: int = 0
    snapshot_manifest_digest: str = ""
    dependency_lock_digest: str = ""
    principal_id: str = ""
    project_id: str = ""
    task_id: str = ""
    retention_class: StorageRetentionClass | str = (
        StorageRetentionClass.TASK)
    external_state: Mapping[str, object] = field(default_factory=dict)
    workspace_layers: Mapping[str, object] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "snapshot_id", "environment_id", "contract_digest", "backend",
            "workspace_digest", "image_digest", "path", "purpose",
            "created_by", "parent_snapshot_id", "snapshot_manifest_digest",
            "dependency_lock_digest", "principal_id",
            "project_id", "task_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.snapshot_id or not self.environment_id:
            raise ValueError("EnvironmentSnapshotRef 缺少 snapshot/environment id")
        object.__setattr__(
            self, "size_bytes", max(0, int(self.size_bytes)))
        object.__setattr__(
            self, "object_count", max(0, int(self.object_count)))
        object.__setattr__(
            self,
            "retention_class",
            StorageRetentionClass(self.retention_class),
        )
        object.__setattr__(
            self, "external_state",
            MappingProxyType(dict(self.external_state)))
        object.__setattr__(
            self, "workspace_layers",
            MappingProxyType(dict(self.workspace_layers)))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "snapshot_id": self.snapshot_id,
            "environment_id": self.environment_id,
            "contract_digest": self.contract_digest,
            "backend": self.backend,
            "workspace_digest": self.workspace_digest,
            "image_digest": self.image_digest,
            "path": self.path,
            "purpose": self.purpose,
            "created_by": self.created_by,
            "parent_snapshot_id": self.parent_snapshot_id,
            "size_bytes": self.size_bytes,
            "object_count": self.object_count,
            "snapshot_manifest_digest": self.snapshot_manifest_digest,
            "dependency_lock_digest": self.dependency_lock_digest,
            "principal_id": self.principal_id,
            "project_id": self.project_id,
            "task_id": self.task_id,
            "retention_class": StorageRetentionClass(
                self.retention_class).value,
            "external_state": dict(self.external_state),
            "workspace_layers": dict(self.workspace_layers),
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls, raw: Mapping[str, object]
    ) -> "EnvironmentSnapshotRef":
        return cls(
            snapshot_id=str(raw.get("snapshot_id") or ""),
            environment_id=str(raw.get("environment_id") or ""),
            contract_digest=str(raw.get("contract_digest") or ""),
            backend=str(raw.get("backend") or ""),
            workspace_digest=str(raw.get("workspace_digest") or ""),
            image_digest=str(raw.get("image_digest") or ""),
            path=str(raw.get("path") or ""),
            purpose=str(raw.get("purpose") or ""),
            created_by=str(raw.get("created_by") or ""),
            parent_snapshot_id=str(raw.get("parent_snapshot_id") or ""),
            size_bytes=_optional_int(raw.get("size_bytes")) or 0,
            object_count=_optional_int(raw.get("object_count")) or 0,
            snapshot_manifest_digest=str(
                raw.get("snapshot_manifest_digest") or ""),
            dependency_lock_digest=str(
                raw.get("dependency_lock_digest") or ""),
            principal_id=str(raw.get("principal_id") or ""),
            project_id=str(raw.get("project_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            retention_class=str(
                raw.get("retention_class")
                or StorageRetentionClass.TASK.value),
            external_state=_mapping(raw.get("external_state")),
            workspace_layers=_mapping(raw.get("workspace_layers")),
            created_at=_optional_float(raw.get("created_at")) or 0.0,
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class EnvironmentInstance:
    instance_id: str
    contract_digest: str
    kind: EnvironmentKind | str
    state: str
    workspace_root: str
    backend: str
    capabilities: EnvironmentCapabilities
    task_id: str = ""
    session_id: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = 0.0
    expires_at: Optional[float] = None
    snapshot_refs: tuple[EnvironmentSnapshotRef, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "instance_id", "contract_digest", "workspace_root", "backend",
            "task_id", "session_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.instance_id:
            raise ValueError("EnvironmentInstance.instance_id 不能为空")
        if not self.workspace_root:
            raise ValueError("EnvironmentInstance.workspace_root 不能为空")
        object.__setattr__(self, "kind", EnvironmentKind(self.kind))
        object.__setattr__(self, "state", _environment_state(self.state))
        object.__setattr__(
            self, "snapshot_refs", tuple(self.snapshot_refs))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self,
            "updated_at",
            max(self.created_at, float(self.updated_at or self.created_at)),
        )
        if self.expires_at is not None:
            object.__setattr__(self, "expires_at", float(self.expires_at))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "instance_id": self.instance_id,
            "contract_digest": self.contract_digest,
            "kind": EnvironmentKind(self.kind).value,
            "state": _environment_state(self.state).value,
            "workspace_root": self.workspace_root,
            "backend": self.backend,
            "capabilities": self.capabilities.to_dict(),
            "task_id": self.task_id,
            "session_id": self.session_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "expires_at": self.expires_at,
            "snapshot_refs": [item.to_dict() for item in self.snapshot_refs],
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "EnvironmentInstance":
        capabilities = _mapping(raw.get("capabilities"))
        return cls(
            instance_id=str(raw.get("instance_id") or ""),
            contract_digest=str(raw.get("contract_digest") or ""),
            kind=str(raw.get("kind") or EnvironmentKind.LOCAL_WORKSPACE.value),
            state=str(raw.get("state") or "requested"),
            workspace_root=str(raw.get("workspace_root") or ""),
            backend=str(raw.get("backend") or ""),
            capabilities=EnvironmentCapabilities(
                backend=str(capabilities.get("backend") or "static"),
                kind=str(capabilities.get("kind") or "local_workspace"),
                isolation=str(capabilities.get("isolation") or "static"),
                filesystem_isolation=bool(
                    capabilities.get("filesystem_isolation", False)),
                network_isolation=bool(
                    capabilities.get("network_isolation", False)),
                domain_egress_control=bool(
                    capabilities.get("domain_egress_control", False)),
                supports_snapshots=bool(
                    capabilities.get("supports_snapshots", False)),
                supports_isolated_workspace=bool(
                    capabilities.get("supports_isolated_workspace", False)),
                supports_secret_broker=bool(
                    capabilities.get("supports_secret_broker", False)),
                supports_gpu=bool(capabilities.get("supports_gpu", False)),
                supports_mounts=bool(
                    capabilities.get("supports_mounts", False)),
                supports_packages=bool(
                    capabilities.get("supports_packages", False)),
                supports_browser=bool(
                    capabilities.get("supports_browser", False)),
                supports_desktop=bool(
                    capabilities.get("supports_desktop", False)),
                supports_code_execution=bool(
                    capabilities.get("supports_code_execution", False)),
                supports_persistent_kernel=bool(
                    capabilities.get("supports_persistent_kernel", False)),
                supports_agent_in_sandbox=bool(
                    capabilities.get("supports_agent_in_sandbox", False)),
                supports_pooling=bool(
                    capabilities.get("supports_pooling", False)),
                supported_os=_strings(capabilities.get("supported_os")),
                supported_architectures=_strings(
                    capabilities.get("supported_architectures")),
                resource_limits=EnvironmentResourceLimits.from_mapping(
                    _mapping(capabilities.get("resource_limits"))),
                metadata=_mapping(capabilities.get("metadata")),
            ),
            task_id=str(raw.get("task_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            created_at=_optional_float(raw.get("created_at")) or 0.0,
            updated_at=_optional_float(raw.get("updated_at")) or 0.0,
            expires_at=_optional_float(raw.get("expires_at")),
            snapshot_refs=tuple(
                EnvironmentSnapshotRef.from_mapping(item)
                for item in _sequence(raw.get("snapshot_refs"))
                if isinstance(item, Mapping) and item.get("snapshot_id")
            ),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class EnvironmentCreateRequest:
    contract: EnvironmentContract
    task_id: str = ""
    session_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "task_id", str(self.task_id or "").strip())
        object.__setattr__(
            self, "session_id", str(self.session_id or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))




class ContainerSessionState(str, Enum):
    """Persistent task-scoped container session lifecycle."""

    CONFIGURED = "configured"
    RUNNING = "running"
    STOPPED = "stopped"
    FAILED = "failed"
    RETAINED = "retained"
    DISPOSED = "disposed"


@dataclass(frozen=True)
class ContainerSessionPolicy:
    """Task-scoped container + named workspace volume policy."""

    enabled: bool = False
    container_name: str = ""
    workspace_volume: str = ""
    workspace_bind_source: str = ""
    workspace_mount: str = ""
    image_reference: str = ""
    image_digest: str = ""
    read_only_rootfs: bool = True
    remove_on_success: bool = True
    retain_on_failure: bool = True
    retention_days: int = 7
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "enabled", bool(self.enabled))
        for name in (
            "container_name", "workspace_volume", "workspace_bind_source",
            "workspace_mount", "image_reference", "image_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        for name in (
            "read_only_rootfs", "remove_on_success", "retain_on_failure",
        ):
            object.__setattr__(self, name, bool(getattr(self, name)))
        object.__setattr__(
            self, "retention_days", max(0, int(self.retention_days)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def uses_named_volume(self) -> bool:
        return not bool(self.workspace_bind_source)

    def to_dict(self) -> dict[str, object]:
        return {
            "enabled": self.enabled,
            "container_name": self.container_name,
            "workspace_volume": self.workspace_volume,
            "workspace_bind_source": self.workspace_bind_source,
            "workspace_mount": self.workspace_mount,
            "image_reference": self.image_reference,
            "image_digest": self.image_digest,
            "read_only_rootfs": self.read_only_rootfs,
            "remove_on_success": self.remove_on_success,
            "retain_on_failure": self.retain_on_failure,
            "retention_days": self.retention_days,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "ContainerSessionPolicy":
        return cls(
            enabled=bool(raw.get("enabled", False)),
            container_name=str(raw.get("container_name") or ""),
            workspace_volume=str(raw.get("workspace_volume") or ""),
            workspace_bind_source=str(
                raw.get("workspace_bind_source") or ""),
            workspace_mount=str(raw.get("workspace_mount") or ""),
            image_reference=str(raw.get("image_reference") or ""),
            image_digest=str(raw.get("image_digest") or ""),
            read_only_rootfs=bool(raw.get("read_only_rootfs", True)),
            remove_on_success=bool(raw.get("remove_on_success", True)),
            retain_on_failure=bool(raw.get("retain_on_failure", True)),
            retention_days=max(
                0, _optional_int(raw.get("retention_days")) or 7),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class ContainerSessionRef:
    """Persisted metadata needed to reattach or rebuild one task container."""

    session_id: str
    environment_id: str
    container_name: str
    workspace_volume: str
    workspace_mount: str
    workspace_bind_source: str = ""
    image_reference: str = ""
    image_digest: str = ""
    backend: str = "container"
    state: ContainerSessionState | str = ContainerSessionState.CONFIGURED
    task_id: str = ""
    created_at: float = field(default_factory=time.time)
    last_seen_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "session_id", "environment_id", "container_name",
            "workspace_volume", "workspace_mount", "workspace_bind_source",
            "image_reference", "image_digest", "backend", "task_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.session_id:
            raise ValueError("ContainerSessionRef.session_id 不能为空")
        if not self.container_name:
            raise ValueError("ContainerSessionRef.container_name 不能为空")
        if not self.workspace_volume:
            raise ValueError("ContainerSessionRef.workspace_volume 不能为空")
        object.__setattr__(
            self, "state", ContainerSessionState(self.state))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "last_seen_at", max(0.0, float(self.last_seen_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "environment_id": self.environment_id,
            "container_name": self.container_name,
            "workspace_volume": self.workspace_volume,
            "workspace_mount": self.workspace_mount,
            "workspace_bind_source": self.workspace_bind_source,
            "image_reference": self.image_reference,
            "image_digest": self.image_digest,
            "backend": self.backend,
            "state": ContainerSessionState(self.state).value,
            "task_id": self.task_id,
            "created_at": self.created_at,
            "last_seen_at": self.last_seen_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "ContainerSessionRef":
        return cls(
            session_id=str(raw.get("session_id") or ""),
            environment_id=str(raw.get("environment_id") or ""),
            container_name=str(raw.get("container_name") or ""),
            workspace_volume=str(raw.get("workspace_volume") or ""),
            workspace_mount=str(raw.get("workspace_mount") or ""),
            workspace_bind_source=str(
                raw.get("workspace_bind_source") or ""),
            image_reference=str(raw.get("image_reference") or ""),
            image_digest=str(raw.get("image_digest") or ""),
            backend=str(raw.get("backend") or "container"),
            state=str(raw.get("state") or "configured"),
            task_id=str(raw.get("task_id") or ""),
            created_at=_optional_float(raw.get("created_at")) or 0.0,
            last_seen_at=_optional_float(raw.get("last_seen_at")) or 0.0,
            metadata=_mapping(raw.get("metadata")),
        )


def container_session_policy_for(
    contract: EnvironmentContract,
    *,
    task_id: str = "",
    session_id: str = "",
    enabled: bool = False,
    remove_on_success: bool = True,
    retain_on_failure: bool = True,
    retention_days: int = 7,
    workspace_host_path: str = "",
) -> ContainerSessionPolicy:
    """Derive deterministic task-scoped container and named volume names.

    ``workspace_host_path`` mounts an isolated task workspace directory into
    the container so Krelcode workspace snapshots/restore see the same files;
    when omitted, a named Docker volume persists the container workspace.
    """
    key = (task_id or session_id or contract.environment_id or "task").strip()
    digest = hashlib.sha256(
        f"{contract.digest}:{key}".encode("utf-8")).hexdigest()[:16]
    mount = str(contract.metadata.get("container_workspace_mount") or "/workspace")
    image_ref = str(contract.image.reference or "python:3.12-slim")
    image_digest = str(contract.image.digest or "")
    return ContainerSessionPolicy(
        enabled=bool(enabled),
        container_name=f"krelcode-{digest}",
        workspace_volume=f"krelcode-ws-{digest}",
        workspace_bind_source=str(workspace_host_path or ""),
        workspace_mount=mount,
        image_reference=image_ref,
        image_digest=image_digest,
        remove_on_success=remove_on_success,
        retain_on_failure=retain_on_failure,
        retention_days=retention_days,
        metadata={
            "contract_digest": contract.digest,
            "key": key,
            "task_id": task_id,
            "session_id": session_id,
        },
    )


class EnvironmentRuntimePort(Protocol):
    def preflight(self, contract: EnvironmentContract) -> EnvironmentCompatibility: ...

    async def create(self, request: EnvironmentCreateRequest) -> EnvironmentInstance: ...

    async def prepare(self, instance_id: str) -> EnvironmentInstance: ...

    def inspect(self, instance_id: str) -> EnvironmentInstance: ...

    async def snapshot(
        self,
        instance_id: str,
        *,
        purpose: str = "",
        created_by: str = "",
        dependency_lock_digest: str = "",
        external_state: Mapping[str, object] | None = None,
    ) -> EnvironmentSnapshotRef: ...

    async def restore(
        self,
        instance_id: str,
        snapshot: EnvironmentSnapshotRef,
    ) -> EnvironmentInstance: ...

    async def dispose(self, instance_id: str) -> bool: ...






def environment_isolation(contract: EnvironmentContract) -> EnvironmentIsolation:
    return _minimum_isolation(contract)




def _environment_state(value: object) -> EnvironmentState:
    if isinstance(value, EnvironmentState):
        return value
    return EnvironmentState(str(value or EnvironmentState.REQUESTED.value))


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, Sequence) and not isinstance(
        value, (bytes, bytearray)
    ):
        return tuple(
            str(item).strip() for item in value if str(item).strip())
    return ()


def _sequence(value: object) -> tuple[object, ...]:
    return tuple(value) if isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray)
    ) else ()


def _mapping(value: object) -> Mapping[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _optional_float(value: object) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _optional_int(value: object) -> Optional[int]:
    if value in (None, ""):
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None




def container_session_expired(
    ref: ContainerSessionRef,
    *,
    now: float,
    default_retention_days: int = 7,
) -> bool:
    """Whether a stopped/retained/failed session has exceeded retention."""
    if ContainerSessionState(ref.state) not in {
        ContainerSessionState.RETAINED,
        ContainerSessionState.STOPPED,
        ContainerSessionState.FAILED,
    }:
        return False
    retention_days = max(0, int(default_retention_days))
    if retention_days <= 0:
        return False
    anchor = max(ref.last_seen_at, ref.created_at)
    return float(now) - anchor >= retention_days * 86_400


def stale_container_sessions(
    refs: Sequence[ContainerSessionRef],
    *,
    active_session_ids: Sequence[str] = (),
    now: float,
    default_retention_days: int = 7,
) -> tuple[ContainerSessionRef, ...]:
    """Find retained/failed sessions safe to sweep (never active ones)."""
    active = {str(item) for item in active_session_ids if str(item)}
    stale = [
        ref for ref in refs
        if ref.session_id not in active
        and container_session_expired(
            ref, now=now, default_retention_days=default_retention_days)
    ]
    stale.sort(key=lambda item: (item.last_seen_at, item.created_at, item.session_id))
    return tuple(stale)


__all__ = [
    "ContainerSessionPolicy",
    "ContainerSessionRef",
    "ContainerSessionState",
    "container_session_expired",
    "container_session_policy_for",
    "stale_container_sessions",
    "CleanupMode",
    "CleanupPolicy",
    "EnvironmentAuditPolicy",
    "EnvironmentCapabilities",
    "EnvironmentCompatibility",
    "EnvironmentContract",
    "EnvironmentCreateRequest",
    "EnvironmentImage",
    "EnvironmentInstance",
    "EnvironmentIsolation",
    "EnvironmentKind",
    "EnvironmentResourceLimits",
    "EnvironmentRuntimePort",
    "EnvironmentSnapshotRef",
    "EnvironmentState",
    "EnvironmentWorkspacePolicy",
    "FilesystemMount",
    "MountMode",
    "NetworkMode",
    "NetworkPolicy",
    "PackageRequirement",
    "PersistenceMode",
    "PersistencePolicy",
    "SecretDelivery",
    "SecretReference",
    "environment_isolation",
]


def _minimum_isolation(contract: EnvironmentContract) -> EnvironmentIsolation:
    value = str(
        contract.metadata.get("minimum_isolation")
        or EnvironmentIsolation.STATIC.value
    )
    try:
        return EnvironmentIsolation(value)
    except ValueError:
        return EnvironmentIsolation.STATIC
