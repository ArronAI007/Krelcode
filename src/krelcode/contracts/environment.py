"""Environment lifecycle, capabilities and compatibility contracts."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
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
    tenant_id: str = ""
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
            "dependency_lock_digest", "tenant_id", "principal_id",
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
            "tenant_id": self.tenant_id,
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
            tenant_id=str(raw.get("tenant_id") or ""),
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


class EnvironmentRuntimePort(Protocol):
    def preflight(self, contract: EnvironmentContract) -> EnvironmentCompatibility: ...

    async def create(self, request: EnvironmentCreateRequest) -> EnvironmentInstance: ...

    async def prepare(self, instance_id: str) -> EnvironmentInstance: ...

    def inspect(self, instance_id: str) -> EnvironmentInstance: ...

    async def snapshot(self, instance_id: str) -> EnvironmentSnapshotRef: ...

    async def restore(
        self,
        instance_id: str,
        snapshot: EnvironmentSnapshotRef,
    ) -> EnvironmentInstance: ...

    async def dispose(self, instance_id: str) -> bool: ...


_ISOLATION_RANK = {
    EnvironmentIsolation.STATIC: 0,
    EnvironmentIsolation.PROCESS: 1,
    EnvironmentIsolation.OS: 2,
    EnvironmentIsolation.CONTAINER: 3,
    EnvironmentIsolation.MICROVM: 4,
    EnvironmentIsolation.VM: 5,
}


def evaluate_environment_contract(
    contract: EnvironmentContract,
    capabilities: EnvironmentCapabilities,
) -> EnvironmentCompatibility:
    errors: list[str] = []
    warnings: list[str] = []
    kind = EnvironmentKind(contract.kind)
    if kind is EnvironmentKind.ISOLATED_WORKSPACE and not (
        capabilities.supports_isolated_workspace
    ):
        errors.append("后端不支持隔离工作区")
    if kind is EnvironmentKind.CONTAINER and (
        EnvironmentIsolation(capabilities.isolation)
        is not EnvironmentIsolation.CONTAINER
    ):
        errors.append("后端不是容器隔离环境")
    if kind in {EnvironmentKind.MANAGED, EnvironmentKind.REMOTE} and (
        capabilities.kind is not kind
    ):
        errors.append(f"后端不是 {kind.value} Environment")

    requested_isolation = _minimum_isolation(contract)
    actual_isolation = EnvironmentIsolation(capabilities.isolation)
    if _ISOLATION_RANK[actual_isolation] < _ISOLATION_RANK[requested_isolation]:
        errors.append(
            f"隔离级别不足: require={requested_isolation.value} "
            f"actual={actual_isolation.value}")

    if contract.image.reference and not capabilities.metadata.get(
        "supports_images", False
    ):
        errors.append("后端不支持声明镜像")
    if contract.image.digest and not capabilities.metadata.get(
        "supports_image_digest", False
    ):
        errors.append("后端不能校验镜像 digest")
    if contract.image.os and capabilities.supported_os and (
        contract.image.os not in capabilities.supported_os
    ):
        errors.append(f"不支持 OS: {contract.image.os}")
    if contract.image.architecture and capabilities.supported_architectures and (
        contract.image.architecture not in capabilities.supported_architectures
    ):
        errors.append(f"不支持 architecture: {contract.image.architecture}")

    network = contract.network
    if network.mode is NetworkMode.DENY and not capabilities.network_isolation:
        if network.require_enforcement:
            errors.append("后端无法保证网络禁用")
        else:
            warnings.append("网络禁用仅由静态命令审计保证")
    if network.mode is NetworkMode.ALLOWLIST:
        if not network.allowed_domains:
            errors.append("ALLOWLIST 网络策略缺少 allowed_domains")
        if network.require_enforcement and not capabilities.domain_egress_control:
            errors.append("后端不能强制执行域名级 egress allowlist")
        elif not capabilities.domain_egress_control:
            warnings.append("域名 allowlist 仅执行静态预检，不是运行时出口控制")
    if network.allow_ingress and not capabilities.metadata.get(
        "supports_ingress", False
    ):
        errors.append("后端不支持 ingress 暴露")

    if contract.secrets and not capabilities.supports_secret_broker:
        errors.append("后端未配置 Action 级 Secret Broker")
    supported_delivery = _strings(
        capabilities.metadata.get("secret_delivery_modes"))
    unsupported_delivery = {
        SecretDelivery(item.delivery).value
        for item in contract.secrets
        if SecretDelivery(item.delivery).value not in supported_delivery
    }
    if contract.secrets and unsupported_delivery:
        errors.append(
            "后端不支持 Secret 投递方式: "
            + ", ".join(sorted(unsupported_delivery)))

    for name in (
        "cpu_seconds", "memory_mb", "storage_mb", "process_limit",
        "gpu_count", "max_open_files",
    ):
        expected = getattr(contract.resources, name)
        actual = getattr(capabilities.resource_limits, name)
        if expected is None:
            continue
        if actual is None:
            errors.append(f"后端未声明资源能力: {name}")
        elif name == "gpu_count" and actual < expected:
            errors.append(f"GPU 数量不足: require={expected} actual={actual}")
        elif name != "gpu_count" and actual > expected:
            errors.append(
                f"后端资源上限超过环境契约: {name} require<={expected} "
                f"actual={actual}")
    if contract.resources.gpu_count and not capabilities.supports_gpu:
        errors.append("后端不支持 GPU")

    if (
        contract.persistence.snapshot_on_start
        or contract.persistence.snapshot_on_complete
    ) and not capabilities.supports_snapshots:
        errors.append("后端不支持 Environment Snapshot")
    if contract.cleanup.require_artifact_transfer and not capabilities.metadata.get(
        "supports_artifact_transfer", False
    ):
        warnings.append("后端未声明 Artifact 转存能力")
    requested_workspace_caps = _strings(
        contract.metadata.get("required_workspace_capabilities"))
    for name in requested_workspace_caps:
        if not bool(getattr(capabilities, name, False)):
            errors.append(f"后端缺少 Workspace 能力: {name}")
    if bool(contract.metadata.get("require_cow")):
        if not any((
            capabilities.supports_reflink,
            capabilities.supports_overlay_mount,
            capabilities.supports_git_worktree,
        )):
            errors.append("后端不支持任务要求的 Copy-on-Write")

    return EnvironmentCompatibility(
        allowed=not errors,
        capabilities=capabilities,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )


def environment_isolation(contract: EnvironmentContract) -> EnvironmentIsolation:
    return _minimum_isolation(contract)


def _minimum_isolation(contract: EnvironmentContract) -> EnvironmentIsolation:
    value = str(
        contract.metadata.get("minimum_isolation")
        or EnvironmentIsolation.STATIC.value
    )
    try:
        return EnvironmentIsolation(value)
    except ValueError:
        return EnvironmentIsolation.STATIC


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


__all__ = [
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
    "evaluate_environment_contract",
]
