"""Durable project workspace and lease contracts."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol


class ProjectWorkspaceStatus(str, Enum):
    ACTIVE = "active"
    IDLE = "idle"
    ARCHIVED = "archived"


class WorkspaceLeaseMode(str, Enum):
    EXCLUSIVE = "exclusive"
    SHARED_READ = "shared_read"
    BRANCH = "branch"


@dataclass(frozen=True)
class WorkspaceContinuation:
    workspace_id: str
    generation: int = 0
    environment_id: str = ""
    snapshot_id: str = ""
    snapshot_contract_digest: str = ""
    snapshot_path: str = ""
    snapshot_backend: str = ""
    image_digest: str = ""
    dependency_layer_id: str = ""
    service_refs: tuple[str, ...] = ()
    browser_state_ref: str = ""

    def __post_init__(self) -> None:
        for name in (
            "workspace_id", "environment_id", "snapshot_id",
            "snapshot_contract_digest", "snapshot_path", "snapshot_backend",
            "image_digest", "dependency_layer_id", "browser_state_ref",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.workspace_id:
            raise ValueError("WorkspaceContinuation.workspace_id 不能为空")
        object.__setattr__(self, "generation", max(0, int(self.generation)))
        object.__setattr__(
            self, "service_refs", _strings(self.service_refs))

    def to_dict(self) -> dict[str, object]:
        return {
            "workspace_id": self.workspace_id,
            "generation": self.generation,
            "environment_id": self.environment_id,
            "snapshot_id": self.snapshot_id,
            "snapshot_contract_digest": self.snapshot_contract_digest,
            "snapshot_path": self.snapshot_path,
            "snapshot_backend": self.snapshot_backend,
            "image_digest": self.image_digest,
            "dependency_layer_id": self.dependency_layer_id,
            "service_refs": list(self.service_refs),
            "browser_state_ref": self.browser_state_ref,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "WorkspaceContinuation":
        return cls(
            workspace_id=str(raw.get("workspace_id") or ""),
            generation=_int(raw.get("generation"), 0),
            environment_id=str(raw.get("environment_id") or ""),
            snapshot_id=str(raw.get("snapshot_id") or ""),
            snapshot_contract_digest=str(
                raw.get("snapshot_contract_digest") or ""),
            snapshot_path=str(raw.get("snapshot_path") or ""),
            snapshot_backend=str(raw.get("snapshot_backend") or ""),
            image_digest=str(raw.get("image_digest") or ""),
            dependency_layer_id=str(
                raw.get("dependency_layer_id") or ""),
            service_refs=_strings(raw.get("service_refs")),
            browser_state_ref=str(raw.get("browser_state_ref") or ""),
        )


@dataclass(frozen=True)
class ProjectWorkspace:
    workspace_id: str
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
            "workspace_id", "tenant_id", "project_id", "session_id",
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
            "workspace_id", "task_id", "session_id", "environment_id",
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
        image_digest: str = "",
        service_refs: tuple[str, ...] = (),
        browser_state_ref: str = "",
    ) -> ProjectWorkspace: ...

    def clear_lease(self, workspace_id: str) -> ProjectWorkspace | None: ...


def workspace_id_for_scope(
    *,
    tenant_id: str,
    project_id: str,
    session_id: str,
    contract_digest: str,
) -> str:
    import hashlib

    scope = "\0".join((
        str(tenant_id or "local"),
        str(project_id or session_id or "default"),
        str(contract_digest or ""),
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
    "ProjectWorkspace",
    "ProjectWorkspaceStatus",
    "ProjectWorkspaceStorePort",
    "WorkspaceContinuation",
    "WorkspaceLease",
    "WorkspaceLeaseMode",
    "workspace_id_for_scope",
]
