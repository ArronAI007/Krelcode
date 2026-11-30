"""Durable project workspace and lease contracts."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol

from .environment import EnvironmentInstance


class ProjectWorkspaceStatus(str, Enum):
    ACTIVE = "active"
    IDLE = "idle"
    ARCHIVED = "archived"


class WorkspaceLeaseMode(str, Enum):
    EXCLUSIVE = "exclusive"
    SHARED_READ = "shared_read"
    BRANCH = "branch"


class WorkspaceMountStrategy(str, Enum):
    COPY = "copy"
    BIND = "bind"
    SOURCE_LINK = "source_link"


class WorkspaceMountMode(str, Enum):
    READ_ONLY = "ro"
    READ_WRITE = "rw"


@dataclass(frozen=True)
class WorkspaceMountPolicy:
    mount_id: str
    source: str
    target: str
    mode: WorkspaceMountMode | str = WorkspaceMountMode.READ_ONLY
    strategy: WorkspaceMountStrategy | str = WorkspaceMountStrategy.COPY
    required: bool = True
    tenant_id: str = ""
    project_id: str = ""
    owner_principal_id: str = ""
    allowed_principal_ids: tuple[str, ...] = ()
    source_version: str = ""
    source_digest: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "mount_id", "source", "target", "tenant_id", "project_id",
            "owner_principal_id", "source_version", "source_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.mount_id or not self.source or not self.target:
            raise ValueError("WorkspaceMountPolicy 缺少 mount/source/target")
        object.__setattr__(self, "mode", WorkspaceMountMode(self.mode))
        object.__setattr__(
            self, "strategy", WorkspaceMountStrategy(self.strategy))
        object.__setattr__(self, "required", bool(self.required))
        object.__setattr__(
            self,
            "allowed_principal_ids",
            _strings(self.allowed_principal_ids),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "mount_id": self.mount_id,
            "source": self.source,
            "target": self.target,
            "mode": WorkspaceMountMode(self.mode).value,
            "strategy": WorkspaceMountStrategy(self.strategy).value,
            "required": self.required,
            "tenant_id": self.tenant_id,
            "project_id": self.project_id,
            "owner_principal_id": self.owner_principal_id,
            "allowed_principal_ids": list(self.allowed_principal_ids),
            "source_version": self.source_version,
            "source_digest": self.source_digest,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "WorkspaceMountPolicy":
        return cls(
            mount_id=str(raw.get("mount_id") or ""),
            source=str(raw.get("source") or ""),
            target=str(raw.get("target") or ""),
            mode=str(raw.get("mode") or WorkspaceMountMode.READ_ONLY.value),
            strategy=str(
                raw.get("strategy") or WorkspaceMountStrategy.COPY.value),
            required=bool(raw.get("required", True)),
            tenant_id=str(raw.get("tenant_id") or ""),
            project_id=str(raw.get("project_id") or ""),
            owner_principal_id=str(
                raw.get("owner_principal_id") or ""),
            allowed_principal_ids=_strings(
                raw.get("allowed_principal_ids")),
            source_version=str(raw.get("source_version") or ""),
            source_digest=str(raw.get("source_digest") or ""),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class WorkspaceMountResult:
    mount_id: str
    source: str
    target: str
    mode: WorkspaceMountMode | str
    strategy: WorkspaceMountStrategy | str
    source_version: str = ""
    source_digest: str = ""
    target_digest: str = ""
    mounted: bool = False
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", WorkspaceMountMode(self.mode))
        object.__setattr__(
            self, "strategy", WorkspaceMountStrategy(self.strategy))
        object.__setattr__(self, "warnings", _strings(self.warnings))

    def to_dict(self) -> dict[str, object]:
        return {
            "mount_id": self.mount_id,
            "source": self.source,
            "target": self.target,
            "mode": WorkspaceMountMode(self.mode).value,
            "strategy": WorkspaceMountStrategy(self.strategy).value,
            "source_version": self.source_version,
            "source_digest": self.source_digest,
            "target_digest": self.target_digest,
            "mounted": self.mounted,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class DependencySnapshot:
    snapshot_id: str
    image_digest: str = ""
    platform: str = ""
    language_versions: Mapping[str, str] = field(default_factory=dict)
    package_manager: str = ""
    lockfile_refs: tuple[str, ...] = ()
    install_steps: tuple[str, ...] = ()
    layer_id: str = ""
    validation_commands: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in (
            "snapshot_id", "image_digest", "platform", "package_manager",
            "layer_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.snapshot_id:
            raise ValueError("DependencySnapshot.snapshot_id 不能为空")
        object.__setattr__(
            self, "lockfile_refs", _strings(self.lockfile_refs))
        object.__setattr__(
            self, "install_steps", _strings(self.install_steps))
        object.__setattr__(
            self, "validation_commands", _strings(self.validation_commands))
        object.__setattr__(
            self,
            "language_versions",
            MappingProxyType({
                str(key): str(value)
                for key, value in self.language_versions.items()
            }),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "snapshot_id": self.snapshot_id,
            "image_digest": self.image_digest,
            "platform": self.platform,
            "language_versions": dict(self.language_versions),
            "package_manager": self.package_manager,
            "lockfile_refs": list(self.lockfile_refs),
            "install_steps": list(self.install_steps),
            "layer_id": self.layer_id,
            "validation_commands": list(self.validation_commands),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "DependencySnapshot":
        language_versions = raw.get("language_versions")
        return cls(
            snapshot_id=str(raw.get("snapshot_id") or ""),
            image_digest=str(raw.get("image_digest") or ""),
            platform=str(raw.get("platform") or ""),
            language_versions={
                str(key): str(value)
                for key, value in (
                    language_versions.items()
                    if isinstance(language_versions, Mapping) else ()
                )
            },
            package_manager=str(raw.get("package_manager") or ""),
            lockfile_refs=_strings(raw.get("lockfile_refs")),
            install_steps=_strings(raw.get("install_steps")),
            layer_id=str(raw.get("layer_id") or ""),
            validation_commands=_strings(raw.get("validation_commands")),
        )


@dataclass(frozen=True)
class RestoreExpectation:
    workspace_id: str
    require_existing_workspace: bool = True
    require_snapshot: bool = True
    require_manifest: bool = True
    minimum_generation: int = 0
    required_mount_ids: tuple[str, ...] = ()
    required_files: tuple[str, ...] = ()
    dependency_snapshot: DependencySnapshot | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "workspace_id", str(self.workspace_id or "").strip())
        if not self.workspace_id:
            raise ValueError("RestoreExpectation.workspace_id 不能为空")
        object.__setattr__(
            self, "minimum_generation",
            max(0, int(self.minimum_generation)),
        )
        object.__setattr__(
            self, "required_mount_ids",
            _strings(self.required_mount_ids),
        )
        object.__setattr__(
            self, "required_files", _strings(self.required_files))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "workspace_id": self.workspace_id,
            "require_existing_workspace": self.require_existing_workspace,
            "require_snapshot": self.require_snapshot,
            "require_manifest": self.require_manifest,
            "minimum_generation": self.minimum_generation,
            "required_mount_ids": list(self.required_mount_ids),
            "required_files": list(self.required_files),
            "dependency_snapshot": (
                self.dependency_snapshot.to_dict()
                if self.dependency_snapshot is not None else None
            ),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class WorkspaceAccessDecision:
    allowed: bool
    workspace_id: str
    principal_id: str = ""
    tenant_id: str = ""
    project_id: str = ""
    basis: str = ""
    reason: str = ""
    policy_version: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "workspace_id", "principal_id", "tenant_id", "project_id",
            "basis", "reason", "policy_version",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "allowed", bool(self.allowed))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "workspace_id": self.workspace_id,
            "principal_id": self.principal_id,
            "tenant_id": self.tenant_id,
            "project_id": self.project_id,
            "basis": self.basis,
            "reason": self.reason,
            "policy_version": self.policy_version,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class SessionAffinity:
    session_id: str
    workspace_id: str
    principal_id: str = ""
    tenant_id: str = ""
    project_id: str = ""
    active_environment_id: str = ""
    active_environment_lease_id: str = ""
    active_workspace_lease_id: str = ""
    current_generation: int = 0
    current_snapshot_id: str = ""
    last_seen_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "session_id", "workspace_id", "principal_id", "tenant_id",
            "project_id", "active_environment_id",
            "active_environment_lease_id", "active_workspace_lease_id",
            "current_snapshot_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.session_id or not self.workspace_id:
            raise ValueError("SessionAffinity 缺少 session/workspace id")
        object.__setattr__(
            self, "current_generation", max(0, int(self.current_generation)))
        object.__setattr__(
            self, "last_seen_at", max(0.0, float(self.last_seen_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "workspace_id": self.workspace_id,
            "principal_id": self.principal_id,
            "tenant_id": self.tenant_id,
            "project_id": self.project_id,
            "active_environment_id": self.active_environment_id,
            "active_environment_lease_id": self.active_environment_lease_id,
            "active_workspace_lease_id": self.active_workspace_lease_id,
            "current_generation": self.current_generation,
            "current_snapshot_id": self.current_snapshot_id,
            "last_seen_at": self.last_seen_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "SessionAffinity":
        return cls(
            session_id=str(raw.get("session_id") or ""),
            workspace_id=str(raw.get("workspace_id") or ""),
            principal_id=str(raw.get("principal_id") or ""),
            tenant_id=str(raw.get("tenant_id") or ""),
            project_id=str(raw.get("project_id") or ""),
            active_environment_id=str(
                raw.get("active_environment_id") or ""),
            active_environment_lease_id=str(
                raw.get("active_environment_lease_id") or ""),
            active_workspace_lease_id=str(
                raw.get("active_workspace_lease_id") or ""),
            current_generation=_int(raw.get("current_generation"), 0),
            current_snapshot_id=str(
                raw.get("current_snapshot_id") or ""),
            last_seen_at=_float(raw.get("last_seen_at"), time.time()),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class WorkspaceContinuation:
    workspace_id: str
    generation: int = 0
    environment_id: str = ""
    snapshot_id: str = ""
    snapshot_contract_digest: str = ""
    snapshot_workspace_digest: str = ""
    snapshot_path: str = ""
    snapshot_backend: str = ""
    image_digest: str = ""
    dependency_layer_id: str = ""
    service_refs: tuple[str, ...] = ()
    browser_state_ref: str = ""
    dependency_snapshot: DependencySnapshot | None = None

    def __post_init__(self) -> None:
        for name in (
            "workspace_id", "environment_id", "snapshot_id",
            "snapshot_contract_digest", "snapshot_workspace_digest",
            "snapshot_path", "snapshot_backend",
            "image_digest", "dependency_layer_id", "browser_state_ref",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.workspace_id:
            raise ValueError("WorkspaceContinuation.workspace_id 不能为空")
        object.__setattr__(self, "generation", max(0, int(self.generation)))
        object.__setattr__(
            self, "service_refs", _strings(self.service_refs))
        if self.dependency_snapshot is not None and not isinstance(
            self.dependency_snapshot, DependencySnapshot
        ):
            raise ValueError("dependency_snapshot 类型错误")

    def to_dict(self) -> dict[str, object]:
        return {
            "workspace_id": self.workspace_id,
            "generation": self.generation,
            "environment_id": self.environment_id,
            "snapshot_id": self.snapshot_id,
            "snapshot_contract_digest": self.snapshot_contract_digest,
            "snapshot_workspace_digest": self.snapshot_workspace_digest,
            "snapshot_path": self.snapshot_path,
            "snapshot_backend": self.snapshot_backend,
            "image_digest": self.image_digest,
            "dependency_layer_id": self.dependency_layer_id,
            "service_refs": list(self.service_refs),
            "browser_state_ref": self.browser_state_ref,
            "dependency_snapshot": (
                self.dependency_snapshot.to_dict()
                if self.dependency_snapshot is not None else None
            ),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "WorkspaceContinuation":
        dependency_snapshot = raw.get("dependency_snapshot")
        return cls(
            workspace_id=str(raw.get("workspace_id") or ""),
            generation=_int(raw.get("generation"), 0),
            environment_id=str(raw.get("environment_id") or ""),
            snapshot_id=str(raw.get("snapshot_id") or ""),
            snapshot_contract_digest=str(
                raw.get("snapshot_contract_digest") or ""),
            snapshot_workspace_digest=str(
                raw.get("snapshot_workspace_digest") or ""),
            snapshot_path=str(raw.get("snapshot_path") or ""),
            snapshot_backend=str(raw.get("snapshot_backend") or ""),
            image_digest=str(raw.get("image_digest") or ""),
            dependency_layer_id=str(
                raw.get("dependency_layer_id") or ""),
            service_refs=_strings(raw.get("service_refs")),
            browser_state_ref=str(raw.get("browser_state_ref") or ""),
            dependency_snapshot=(
                DependencySnapshot.from_mapping(dependency_snapshot)
                if isinstance(dependency_snapshot, Mapping) else None
            ),
        )


@dataclass(frozen=True)
class ProjectWorkspace:
    workspace_id: str
    owner_principal_id: str = ""
    tenant_id: str = ""
    project_id: str = ""
    session_id: str = ""
    generation: int = 0
    status: ProjectWorkspaceStatus | str = ProjectWorkspaceStatus.IDLE
    latest_environment_id: str = ""
    latest_continuation: WorkspaceContinuation | None = None
    retention: str = "project"
    lease_id: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "workspace_id", "owner_principal_id", "tenant_id", "project_id",
            "session_id",
            "latest_environment_id", "retention", "lease_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.workspace_id:
            raise ValueError("ProjectWorkspace.workspace_id 不能为空")
        object.__setattr__(
            self, "generation", max(0, int(self.generation)))
        object.__setattr__(self, "status", ProjectWorkspaceStatus(self.status))
        object.__setattr__(
            self,
            "created_at",
            max(0.0, float(self.created_at or time.time())),
        )
        object.__setattr__(
            self,
            "updated_at",
            max(self.created_at, float(self.updated_at or time.time())),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "workspace_id": self.workspace_id,
            "owner_principal_id": self.owner_principal_id,
            "tenant_id": self.tenant_id,
            "project_id": self.project_id,
            "session_id": self.session_id,
            "generation": self.generation,
            "status": ProjectWorkspaceStatus(self.status).value,
            "latest_environment_id": self.latest_environment_id,
            "latest_continuation": (
                self.latest_continuation.to_dict()
                if self.latest_continuation is not None else None
            ),
            "retention": self.retention,
            "lease_id": self.lease_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "ProjectWorkspace":
        continuation = raw.get("latest_continuation")
        return cls(
            workspace_id=str(raw.get("workspace_id") or ""),
            owner_principal_id=str(
                raw.get("owner_principal_id") or ""),
            tenant_id=str(raw.get("tenant_id") or ""),
            project_id=str(raw.get("project_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            generation=_int(raw.get("generation"), 0),
            status=str(raw.get("status") or ProjectWorkspaceStatus.IDLE.value),
            latest_environment_id=str(
                raw.get("latest_environment_id") or ""),
            latest_continuation=(
                WorkspaceContinuation.from_mapping(continuation)
                if isinstance(continuation, Mapping) else None
            ),
            retention=str(raw.get("retention") or "project"),
            lease_id=str(raw.get("lease_id") or ""),
            created_at=_float(raw.get("created_at"), time.time()),
            updated_at=_float(raw.get("updated_at"), time.time()),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class WorkspaceLease:
    lease_id: str
    workspace_id: str
    task_id: str = ""
    session_id: str = ""
    principal_id: str = ""
    mode: WorkspaceLeaseMode | str = WorkspaceLeaseMode.EXCLUSIVE
    base_generation: int = 0
    environment_id: str = ""
    acquired_at: float = field(default_factory=time.time)
    expires_at: float | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "lease_id",
            str(self.lease_id or f"wslease-{uuid.uuid4().hex[:16]}"),
        )
        for name in (
            "workspace_id", "task_id", "session_id", "principal_id",
            "environment_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.workspace_id:
            raise ValueError("WorkspaceLease.workspace_id 不能为空")
        object.__setattr__(self, "mode", WorkspaceLeaseMode(self.mode))
        object.__setattr__(
            self, "base_generation", max(0, int(self.base_generation)))
        object.__setattr__(
            self, "acquired_at", max(0.0, float(self.acquired_at)))
        if self.expires_at is not None:
            object.__setattr__(self, "expires_at", float(self.expires_at))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "lease_id": self.lease_id,
            "workspace_id": self.workspace_id,
            "task_id": self.task_id,
            "session_id": self.session_id,
            "principal_id": self.principal_id,
            "mode": WorkspaceLeaseMode(self.mode).value,
            "base_generation": self.base_generation,
            "environment_id": self.environment_id,
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
            "metadata": dict(self.metadata),
        }


class ProjectWorkspaceStorePort(Protocol):
    def get(self, workspace_id: str) -> ProjectWorkspace | None: ...

    def get_or_create(
        self,
        workspace_id: str,
        *,
        principal_id: str = "",
        tenant_id: str = "",
        project_id: str = "",
        session_id: str = "",
        retention: str = "project",
    ) -> ProjectWorkspace: ...

    def record_lease(self, lease: WorkspaceLease) -> ProjectWorkspace: ...

    def record_completion(
        self,
        workspace_id: str,
        *,
        environment_id: str,
        snapshot: Mapping[str, object] | None = None,
        dependency_layer_id: str = "",
        dependency_snapshot: DependencySnapshot | None = None,
        image_digest: str = "",
        service_refs: tuple[str, ...] = (),
        browser_state_ref: str = "",
    ) -> ProjectWorkspace: ...

    def clear_lease(self, workspace_id: str) -> ProjectWorkspace | None: ...


class WorkspaceMountPort(Protocol):
    def apply(
        self,
        instance: EnvironmentInstance,
        policies: tuple[WorkspaceMountPolicy, ...],
        *,
        principal_id: str,
        tenant_id: str,
        project_id: str,
    ) -> tuple[WorkspaceMountResult, ...]: ...


def workspace_id_for_scope(
    *,
    tenant_id: str,
    project_id: str,
    session_id: str,
    principal_id: str = "",
    contract_digest: str = "",
) -> str:
    import hashlib

    del contract_digest
    if project_id:
        scope_id = f"project:{project_id}"
    elif principal_id:
        scope_id = f"principal:{principal_id}"
    else:
        scope_id = f"session:{session_id or 'default'}"
    scope = "\0".join((
        str(tenant_id or "local"),
        scope_id,
    ))
    return "workspace-" + hashlib.sha256(
        scope.encode("utf-8")).hexdigest()[:24]


def _strings(value: object) -> tuple[str, ...]:
    values: tuple[object, ...]
    if isinstance(value, str):
        values = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = tuple(value)
    else:
        values = ()
    return tuple(dict.fromkeys(
        text for item in values if (text := str(item).strip())))


def _mapping(value: object) -> Mapping[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _int(value: object, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _float(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


__all__ = [
    "DependencySnapshot",
    "ProjectWorkspace",
    "ProjectWorkspaceStatus",
    "ProjectWorkspaceStorePort",
    "RestoreExpectation",
    "SessionAffinity",
    "WorkspaceAccessDecision",
    "WorkspaceContinuation",
    "WorkspaceLease",
    "WorkspaceLeaseMode",
    "WorkspaceMountMode",
    "WorkspaceMountPort",
    "WorkspaceMountPolicy",
    "WorkspaceMountResult",
    "WorkspaceMountStrategy",
    "workspace_id_for_scope",
]
