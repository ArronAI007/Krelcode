"""Ports for storing and mounting project workspaces.

Split out of ``contracts.workspace_runtime``."""

from __future__ import annotations

from .environment import EnvironmentInstance
from typing import Mapping, Protocol

from .workspace_lifecycle import (
    DependencySnapshot,
    ProjectWorkspace,
    WorkspaceLease,
    WorkspaceLeaseAcquisition,
)

from krelcode.contracts.workspace_runtime import WorkspaceMountPolicy, WorkspaceMountResult

__all__ = [
    "ProjectWorkspaceStorePort",
    "WorkspaceMountPort",
    "workspace_id_for_scope",
]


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

    def acquire_lease(
        self,
        lease: WorkspaceLease,
        *,
        now: float | None = None,
    ) -> WorkspaceLeaseAcquisition: ...

    def bind_lease_fence(
        self,
        workspace_id: str,
        *,
        lease_id: str,
        execution_epoch: int,
        fence_token: str,
        expires_at: float | None = None,
    ) -> ProjectWorkspace: ...

    def validate_lease(
        self,
        workspace_id: str,
        *,
        task_id: str,
        lease_id: str,
        execution_epoch: int,
        fence_token: str,
        now: float | None = None,
    ) -> bool: ...

    def record_completion(
        self,
        workspace_id: str,
        *,
        environment_id: str,
        expected_lease_id: str = "",
        expected_generation: int | None = None,
        execution_epoch: int = 0,
        fence_token: str = "",
        allow_expired_lease: bool = False,
        now: float | None = None,
        snapshot: Mapping[str, object] | None = None,
        dependency_layer_id: str = "",
        dependency_snapshot: DependencySnapshot | None = None,
        image_digest: str = "",
        service_refs: tuple[str, ...] = (),
        browser_state_ref: str = "",
    ) -> ProjectWorkspace: ...

    def clear_lease(
        self,
        workspace_id: str,
        *,
        expected_lease_id: str = "",
        expected_generation: int = 0,
        execution_epoch: int = 0,
        fence_token: str = "",
    ) -> ProjectWorkspace | None: ...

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
