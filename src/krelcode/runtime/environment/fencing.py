"""Combined Workspace Lease and Execution Fence validation."""

from __future__ import annotations

from typing import Callable

from ...contracts.workspace_control import (
    WorkspaceFencingEvent,
    WorkspaceFencingEventType,
)
from krelcode.contracts.workspace_ports import ProjectWorkspaceStorePort
from krelcode.contracts.runtime_ports import ExecutionFenceValidatorPort


class LocalWorkspaceFenceValidator:
    def __init__(
        self,
        workspace_store: ProjectWorkspaceStorePort,
        *,
        execution_fence_validator: ExecutionFenceValidatorPort | None = None,
        task_state_lookup: Callable[[str], object] | None = None,
        metrics_store: object | None = None,
    ) -> None:
        self.workspace_store = workspace_store
        self.execution_fence_validator = execution_fence_validator
        self.task_state_lookup = task_state_lookup
        self.metrics_store = metrics_store

    def __call__(
        self,
        task_id: str,
        workspace_id: str,
        lease_id: str,
        execution_epoch: int,
        fence_token: str,
    ) -> bool:
        validate_lease = getattr(
            self.workspace_store, "validate_lease", None)
        if not callable(validate_lease):
            return False
        workspace_allowed = bool(validate_lease(
            workspace_id,
            task_id=task_id,
            lease_id=lease_id,
            execution_epoch=execution_epoch,
            fence_token=fence_token,
        ))
        if not workspace_allowed:
            return False
        if not exec_fence_required(
            self.task_state_lookup,
            task_id,
        ):
            return True
        validator = self.execution_fence_validator
        if not callable(validator):
            self._reject(task_id, workspace_id, lease_id, execution_epoch)
            return False
        try:
            allowed = bool(validator(
                task_id,
                execution_epoch=execution_epoch,
                fence_token=fence_token,
                workspace_id=workspace_id,
            ))
        except Exception:
            allowed = False
        if not allowed:
            self._reject(task_id, workspace_id, lease_id, execution_epoch)
        return allowed

    def _reject(
        self,
        task_id: str,
        workspace_id: str,
        lease_id: str,
        execution_epoch: int,
    ) -> None:
        recorder = getattr(self.metrics_store, "record", None)
        if not callable(recorder):
            return
        try:
            recorder(WorkspaceFencingEvent(
                event_type=WorkspaceFencingEventType.FENCE_REJECTED,
                task_id=task_id,
                workspace_id=workspace_id,
                lease_id=lease_id,
                execution_epoch=execution_epoch,
                metadata={"validator": "execution_fence"},
            ))
        except Exception:
            pass


def exec_fence_required(
    lookup: Callable[[str], object] | None,
    task_id: str,
) -> bool:
    if lookup is None:
        return True
    try:
        state = lookup(task_id)
    except (KeyError, RuntimeError):
        return False
    return state is not None and bool(
        str(getattr(state, "fence_token", "") or ""))


__all__ = ["LocalWorkspaceFenceValidator"]
