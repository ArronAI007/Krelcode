"""Environment-bound query startup and completion bookkeeping."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from typing import Any, Optional, Protocol

from ...contracts.agent import AgentContract
from ...contracts.application import ApplicationRequest
from ...contracts.environment import EnvironmentInstance, EnvironmentSnapshotRef
from ...contracts.environment_runtime import (
    EnvironmentLease,
    EnvironmentLifecyclePort,
    EnvironmentLoadProfile,
)
from ...contracts.runtime import RuntimeSandboxBinding
from ...contracts.task_lifecycle import TaskCancelMode, TaskContinuation
from ...contracts.workspace_runtime import (
    ProjectWorkspaceStorePort,
    WorkspaceLease,
    WorkspaceLeaseMode,
    workspace_id_for_scope,
)
from ...core.messages import ImageRef
from .query import QuerySession


class EnvironmentQueryHost(Protocol):
    environment_lifecycle: Optional[EnvironmentLifecyclePort]
    environment_pool: Optional[object]
    workspace_store: Optional[ProjectWorkspaceStorePort]
    task_runtime: Optional[object]
    sandbox_binding: Optional[RuntimeSandboxBinding]
    _session_id: str
    _control_tasks: set[asyncio.Task[object]]
    _environment_leases: dict[str, EnvironmentLease]
    _suspended_environments: dict[str, EnvironmentLease]
    _environment_suspend_lock: asyncio.Lock
    _turn: object
    last_close_errors: tuple[str, ...]

    def start_query(
        self,
        message: str,
        *,
        images: Optional[list[ImageRef]] = None,
        tool_allowlist: Optional[list[str]] = None,
        reminder_ids: Optional[list[str]] = None,
        application_request: Optional[ApplicationRequest] = None,
        agent_contract: Optional[AgentContract] = None,
        task_id: str = "",
        parent_task_id: str = "",
        session_id: str = "",
        idempotency_key: str = "",
        call_id: str = "",
        continuation: Optional[TaskContinuation] = None,
        cancel_mode: TaskCancelMode | str = TaskCancelMode.COOPERATIVE,
        environment: Optional[EnvironmentInstance] = None,
    ) -> QuerySession: ...

    async def _finish_environment_lease(
        self,
        lease: EnvironmentLease,
        success: bool,
    ) -> None: ...

    async def _finish_environment_for_task(
        self,
        task_id: str,
        success: bool,
    ) -> None: ...

    def _record_workspace_completion(
        self,
        lease: EnvironmentLease,
        completion: object,
    ) -> None: ...

    async def _suspend_environment_for_waiting(self, task_id: str) -> None: ...

    async def _resume_environment_from_waiting(self, task_id: str) -> None: ...


class EnvironmentQueryMixin:
    async def start_query_with_environment(
        self: EnvironmentQueryHost,
        message: str,
        *,
        images: Optional[list[ImageRef]] = None,
        tool_allowlist: Optional[list[str]] = None,
        reminder_ids: Optional[list[str]] = None,
        application_request: Optional[ApplicationRequest] = None,
        agent_contract: Optional[AgentContract] = None,
        task_id: str = "",
        parent_task_id: str = "",
        session_id: str = "",
        idempotency_key: str = "",
        call_id: str = "",
        continuation: Optional[TaskContinuation] = None,
        cancel_mode: TaskCancelMode | str = TaskCancelMode.COOPERATIVE,
    ) -> QuerySession:
        contract = (
            self.sandbox_binding.environment
            if self.sandbox_binding is not None else None
        )
        if self.environment_lifecycle is None or contract is None:
            return self.start_query(
                message,
                images=images,
                tool_allowlist=tool_allowlist,
                reminder_ids=reminder_ids,
                application_request=application_request,
                agent_contract=agent_contract,
                task_id=task_id,
                parent_task_id=parent_task_id,
                session_id=session_id,
                idempotency_key=idempotency_key,
                call_id=call_id,
                continuation=continuation,
                cancel_mode=cancel_mode,
            )
        resolved_task_id = task_id or f"task-{uuid.uuid4().hex[:16]}"
        resolved_session_id = session_id or self._session_id
        metadata = dict(contract.metadata)
        tenant_id = str(
            metadata.get("tenant_id") or metadata.get("organization_id") or "")
        project_id = str(metadata.get("project_id") or "")
        workspace_id = str(
            metadata.get("workspace_id")
            or workspace_id_for_scope(
                tenant_id=tenant_id,
                project_id=project_id,
                session_id=resolved_session_id,
                contract_digest=contract.digest,
            )
        )
        workspace = None
        workspace_continuation = (
            continuation.workspace_continuation
            if continuation is not None else None
        )
        if self.workspace_store is not None:
            workspace = self.workspace_store.get_or_create(
                workspace_id,
                tenant_id=tenant_id,
                project_id=project_id,
                session_id=resolved_session_id,
                retention=str(metadata.get("retention") or "project"),
            )
            if workspace_continuation is None:
                workspace_continuation = workspace.latest_continuation
        restore_snapshot = _snapshot_from_workspace_continuation(
            workspace_continuation)
        acquire = getattr(self.environment_pool, "acquire", None)
        if callable(acquire):
            lease = await acquire(
                contract,
                task_id=resolved_task_id,
                session_id=resolved_session_id,
                restore_snapshot=restore_snapshot,
                load_profile=EnvironmentLoadProfile.LONG_RUNNING,
                workspace_id=workspace_id,
            )
        else:
            lease = await self.environment_lifecycle.start(
                contract,
                task_id=resolved_task_id,
                session_id=resolved_session_id,
                load_profile=EnvironmentLoadProfile.LONG_RUNNING,
                restore_snapshot=restore_snapshot,
            )
        workspace_lease = None
        if self.workspace_store is not None and workspace is not None:
            workspace_lease = WorkspaceLease(
                lease_id="",
                workspace_id=workspace.workspace_id,
                task_id=resolved_task_id,
                session_id=resolved_session_id,
                mode=WorkspaceLeaseMode.EXCLUSIVE,
                base_generation=workspace.generation,
                environment_id=lease.instance.instance_id,
            )
            workspace = self.workspace_store.record_lease(workspace_lease)
            lease = replace(
                lease,
                metadata={
                    **dict(lease.metadata),
                    "workspace_id": workspace.workspace_id,
                    "workspace_lease_id": workspace_lease.lease_id,
                    "workspace_generation": workspace.generation,
                },
            )
        self._environment_leases[resolved_task_id] = lease
        try:
            query = self.start_query(
                message,
                images=images,
                tool_allowlist=tool_allowlist,
                reminder_ids=reminder_ids,
                application_request=application_request,
                agent_contract=agent_contract,
                task_id=resolved_task_id,
                parent_task_id=parent_task_id,
                session_id=session_id,
                idempotency_key=idempotency_key,
                call_id=call_id,
                continuation=continuation,
                cancel_mode=cancel_mode,
                environment=lease.instance,
            )
        except Exception:
            await self._finish_environment_for_task(
                resolved_task_id, success=False)
            raise

        def finish_environment(finished: asyncio.Task[str]) -> None:
            success = (
                not finished.cancelled()
                and finished.exception() is None
            )
            task = asyncio.create_task(self._finish_environment_for_task(
                resolved_task_id, success))
            self._control_tasks.add(task)
            task.add_done_callback(self._control_tasks.discard)

        query.task.add_done_callback(finish_environment)
        return query

    async def _finish_environment_for_task(
        self: EnvironmentQueryHost,
        task_id: str,
        success: bool,
    ) -> None:
        lease = self._environment_leases.pop(task_id, None)
        if lease is None:
            suspended = self._suspended_environments.pop(task_id, None)
            if suspended is not None and self.workspace_store is not None:
                workspace_id = str(
                    suspended.metadata.get("workspace_id") or "")
                if workspace_id:
                    self.workspace_store.clear_lease(workspace_id)
            return
        await self._finish_environment_lease(lease, success=success)

    async def _suspend_environment_for_waiting(
        self: Any,
        task_id: str,
    ) -> None:
        async with self._environment_suspend_lock:
            lease = self._environment_leases.pop(task_id, None)
            if lease is None:
                return
            self._suspended_environments[task_id] = lease
            await self._finish_environment_lease(lease, success=True)

    async def _resume_environment_from_waiting(
        self: Any,
        task_id: str,
    ) -> None:
        async with self._environment_suspend_lock:
            previous = self._suspended_environments.pop(task_id, None)
            if previous is None or task_id in self._environment_leases:
                return
            workspace_id = str(
                previous.metadata.get("workspace_id") or "")
            workspace_continuation = None
            if self.workspace_store is not None and workspace_id:
                workspace = self.workspace_store.get(workspace_id)
                if workspace is not None:
                    workspace_continuation = workspace.latest_continuation
            snapshot = _snapshot_from_workspace_continuation(
                workspace_continuation)
            restore_snapshot = (
                snapshot if snapshot is not None else None)
            acquire = getattr(self.environment_pool, "acquire", None)
            if callable(acquire):
                lease = await acquire(
                    previous.contract,
                    task_id=task_id,
                    session_id=previous.session_id,
                    restore_snapshot=restore_snapshot,
                    load_profile=previous.deployment_mode,
                    workspace_id=workspace_id,
                )
            else:
                assert self.environment_lifecycle is not None
                lease = await self.environment_lifecycle.start(
                    previous.contract,
                    task_id=task_id,
                    session_id=previous.session_id,
                    load_profile=previous.deployment_mode,
                    restore_snapshot=restore_snapshot,
                )
            lease = replace(
                lease,
                metadata={
                    **dict(previous.metadata),
                    **dict(lease.metadata),
                },
            )
            if self.workspace_store is not None and workspace_id:
                workspace = self.workspace_store.get_or_create(workspace_id)
                self.workspace_store.record_lease(WorkspaceLease(
                    lease_id="",
                    workspace_id=workspace_id,
                    task_id=task_id,
                    session_id=previous.session_id,
                    base_generation=workspace.generation,
                    environment_id=lease.instance.instance_id,
                ))
            self._environment_leases[task_id] = lease
            bind = getattr(self._turn, "bind_environment", None)
            if callable(bind):
                bind(lease.instance)

    async def _finish_environment_lease(
        self: EnvironmentQueryHost,
        lease: EnvironmentLease,
        success: bool,
    ) -> None:
        if self.environment_lifecycle is None:
            return
        try:
            release = getattr(self.environment_pool, "release", None)
            if callable(release):
                completion = await release(
                    lease,
                    success=success,
                    actor="runtime",
                    keep_for_reuse=lease.contract.persistence.retain_workspace,
                )
            else:
                completion = await self.environment_lifecycle.finish(
                    lease,
                    success=success,
                    actor="runtime",
                )
            self._record_workspace_completion(lease, completion)
        except Exception as exc:
            self.last_close_errors = (
                *self.last_close_errors,
                f"environment lifecycle: {type(exc).__name__}: {exc}",
            )

    def _record_workspace_completion(
        self: EnvironmentQueryHost,
        lease: EnvironmentLease,
        completion: object,
    ) -> None:
        if self.workspace_store is None:
            return
        workspace_id = str(lease.metadata.get("workspace_id") or "")
        if not workspace_id:
            return
        snapshot = getattr(completion, "snapshot_ref", None)
        workspace = self.workspace_store.record_completion(
            workspace_id,
            environment_id=str(getattr(completion, "environment_id", "")),
            snapshot=(
                snapshot.to_dict()
                if isinstance(snapshot, EnvironmentSnapshotRef) else None
            ),
            dependency_layer_id=str(
                lease.metadata.get("dependency_layer_id") or ""),
            image_digest=str(lease.metadata.get("image_digest") or ""),
            service_refs=_string_tuple(lease.metadata.get("service_refs")),
            browser_state_ref=str(
                lease.metadata.get("browser_state_ref") or ""),
        )
        if workspace.latest_continuation is None:
            return
        record_continuation = (
            getattr(self.task_runtime, "record_continuation", None)
            if self.task_runtime is not None else None
        )
        if not callable(record_continuation) or not lease.task_id:
            return
        try:
            inspect = getattr(self.task_runtime, "inspect", None)
            if not callable(inspect):
                return
            state = inspect(lease.task_id)
            continuation = getattr(state, "continuation", None)
            if continuation is None:
                return
            record_continuation(
                lease.task_id,
                replace(
                    continuation,
                    workspace_continuation=workspace.latest_continuation,
                ),
            )
        except (KeyError, RuntimeError, TypeError, ValueError):
            return


def _snapshot_from_workspace_continuation(
    continuation: object | None,
) -> Optional[EnvironmentSnapshotRef]:
    if continuation is None:
        return None
    snapshot_id = str(getattr(continuation, "snapshot_id", "") or "")
    if not snapshot_id:
        return None
    return EnvironmentSnapshotRef(
        snapshot_id=snapshot_id,
        environment_id=str(getattr(continuation, "environment_id", "") or ""),
        contract_digest=str(
            getattr(continuation, "snapshot_contract_digest", "") or ""),
        backend=str(getattr(continuation, "snapshot_backend", "") or ""),
        path=str(getattr(continuation, "snapshot_path", "") or ""),
    )


def _string_tuple(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(str(item) for item in value)
    return ()


__all__ = ["EnvironmentQueryHost", "EnvironmentQueryMixin"]
