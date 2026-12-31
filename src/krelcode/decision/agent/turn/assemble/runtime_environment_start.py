"""Environment preparation for a turn: lease, workspace and fence acquisition."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type"

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import replace
from typing import Any, Mapping, Optional, cast
from krelcode.contracts.agent import AgentContract
from krelcode.contracts.capacity import TaskReadyStage
from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.environment_runtime import EnvironmentLease, EnvironmentLoadProfile
from krelcode.contracts.task_lifecycle import TaskCancelMode
from krelcode.contracts.task_lifecycle import TaskContinuation
from krelcode.contracts.workspace_lifecycle import (
    DependencySnapshot,
    RestoreExpectation,
    WorkspaceLease,
    WorkspaceLeaseAcquisition,
)
from krelcode.contracts.workspace_ports import WorkspaceMountPort, workspace_id_for_scope
from krelcode.contracts.workspace_runtime import WorkspaceLeaseAcquireMode, WorkspaceLeaseMode
from krelcode.core.messages import ImageRef
from ..entry.query import QuerySession
from .runtime_environment_support import (
    EnvironmentQueryHost,
    _restore_expectation,
    _running_fallback,
    _snapshot_from_workspace_continuation,
    _string_tuple,
    _unconfirmed_side_effect_ids,
    _validate_restore_expectation,
    _workspace_mount_policies,
)


class EnvironmentStartMixin:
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
            self._record_ready_stage(
                resolved_task_id, TaskReadyStage.ENVIRONMENT_REQUESTED)
            previous_query = self._query
            previous_task = getattr(previous_query, "task", None)
            if previous_task is not None and not previous_task.done():
                await previous_task
            await asyncio.sleep(0)
            pending_finishes = tuple(self._control_tasks)
            if pending_finishes:
                await asyncio.gather(*pending_finishes, return_exceptions=True)
            metadata = dict(contract.metadata)
            principal_id = str(
                getattr(self.runtime_identity, "principal_id", "") or ""
            )
            project_id = str(metadata.get("project_id") or "")
            raw_dependency_snapshot = metadata.get("dependency_snapshot")
            dependency_snapshot = (
                DependencySnapshot.from_mapping(raw_dependency_snapshot)
                if isinstance(raw_dependency_snapshot, Mapping) else None
            )
            capability_grant = None
            inspect_task = getattr(self.task_runtime, "inspect", None)
            if callable(inspect_task):
                try:
                    capability_grant = getattr(
                        inspect_task(resolved_task_id),
                        "capability_grant",
                        None,
                    )
                except (KeyError, RuntimeError):
                    capability_grant = None
            affinity = None
            affinity_get = getattr(self.affinity_store, "get", None)
            if callable(affinity_get):
                affinity = affinity_get(resolved_session_id)
            workspace_id = str(
                metadata.get("workspace_id")
                or (affinity.workspace_id if affinity is not None else "")
                or workspace_id_for_scope(
                    project_id=project_id,
                    session_id=resolved_session_id,
                    principal_id=principal_id,
                )
            )
            workspace = None
            restore_expectation: Optional[RestoreExpectation] = None
            workspace_continuation = (
                continuation.workspace_continuation
                if continuation is not None else None
            )
            if self.workspace_store is not None:
                workspace = self.workspace_store.get_or_create(
                    workspace_id,
                    principal_id=principal_id,
                    project_id=project_id,
                    session_id=resolved_session_id,
                    retention=str(metadata.get("retention") or "project"),
                )
                if workspace_continuation is None:
                    workspace_continuation = workspace.latest_continuation
                if contract.workspace.enabled and workspace.generation > 0:
                    restore_expectation = _restore_expectation(
                        workspace,
                        workspace_continuation,
                        metadata,
                    )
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
                    metadata={
                        "workspace_id": workspace_id,
                        "principal_id": principal_id,
                        "project_id": project_id,
                        "capability_grant": (
                            capability_grant.to_dict()
                            if capability_grant is not None else {}
                        ),
                    },
                )
            else:
                lease = await self.environment_lifecycle.start(
                    contract,
                    task_id=resolved_task_id,
                    session_id=resolved_session_id,
                    load_profile=EnvironmentLoadProfile.LONG_RUNNING,
                    restore_snapshot=restore_snapshot,
                    metadata={
                        "workspace_id": workspace_id,
                        "principal_id": principal_id,
                        "project_id": project_id,
                        "capability_grant": (
                            capability_grant.to_dict()
                            if capability_grant is not None else {}
                        ),
                    },
                )
            self._environment_leases[resolved_task_id] = lease
            try:
                self._record_ready_stage(
                    resolved_task_id,
                    TaskReadyStage.ENVIRONMENT_ALLOCATED,
                    pool_reuse=bool(lease.metadata.get("pool_reuse")),
                    prewarmed=bool(lease.metadata.get("prewarmed")),
                )
                if not lease.metadata.get("pool_reuse"):
                    self._record_ready_stage(
                        resolved_task_id,
                        TaskReadyStage.COLD_START_COMPLETED,
                    )
                workspace_lease = None
                if self.workspace_store is not None and workspace is not None:
                    acquisition = await self._acquire_workspace_lease(
                        workspace,
                        task_id=resolved_task_id,
                        session_id=resolved_session_id,
                        principal_id=principal_id,
                        environment_lease=lease,
                    )
                    workspace = acquisition.workspace
                    workspace_lease = acquisition.lease
                    lease = replace(
                        lease,
                        metadata={
                            **dict(lease.metadata),
                            "workspace_id": workspace.workspace_id,
                            "workspace_lease_id": workspace_lease.lease_id,
                            "workspace_generation": workspace.generation,
                            "execution_epoch": workspace_lease.execution_epoch,
                            "fence_token": workspace_lease.fence_token,
                            "principal_id": principal_id,
                            "project_id": project_id,
                            "dependency_layer_id": str(
                                metadata.get("dependency_layer_id")
                                or (
                                    dependency_snapshot.layer_id
                                    if dependency_snapshot is not None else ""
                                )
                            ),
                            "image_digest": str(
                                metadata.get("image_digest")
                                or (
                                    dependency_snapshot.image_digest
                                    if dependency_snapshot is not None else ""
                                )
                            ),
                            "dependency_snapshot": (
                                dependency_snapshot.to_dict()
                                if dependency_snapshot is not None else {}
                            ),
                        },
                    )
                    self._environment_leases[resolved_task_id] = lease
                    mount_policies = _workspace_mount_policies(metadata)
                    if mount_policies:
                        mount = getattr(self.workspace_mount_port, "apply", None)
                        if not callable(mount):
                            raise RuntimeError("WorkspaceMountPort 未配置")
                        mount_results = mount(
                            lease.instance,
                            mount_policies,
                            principal_id=principal_id,
                            project_id=project_id,
                        )
                        lease = replace(
                            lease,
                            metadata={
                                **dict(lease.metadata),
                                "workspace_mounts": [
                                    result.to_dict() for result in mount_results
                                ],
                            },
                        )
                    self._upsert_affinity(
                        workspace,
                        session_id=resolved_session_id,
                        principal_id=principal_id,
                        active_environment_id=lease.instance.instance_id,
                        active_environment_lease_id=lease.lease_id,
                        active_workspace_lease_id=workspace_lease.lease_id,
                    )
                if restore_expectation is not None:
                    lease = replace(
                        lease,
                        metadata={
                            **dict(lease.metadata),
                            "restore_expectation": restore_expectation.to_dict(),
                        },
                    )
                if restore_expectation is not None:
                    _validate_restore_expectation(
                        restore_expectation,
                        lease.instance,
                        lease.metadata,
                    )
                lease = replace(
                    lease,
                    instance=replace(
                        lease.instance,
                        metadata={
                            **dict(lease.instance.metadata),
                            "workspace_id": str(
                                lease.metadata.get("workspace_id") or ""),
                        },
                    ),
                )
                for stage in (
                    TaskReadyStage.WORKSPACE_READY,
                    TaskReadyStage.DEPENDENCIES_READY,
                    TaskReadyStage.SERVICES_READY,
                    TaskReadyStage.CREDENTIALS_READY,
                    TaskReadyStage.COMMAND_CHANNEL_READY,
                    TaskReadyStage.FIRST_TOOL_EXECUTABLE,
                ):
                    self._record_ready_stage(resolved_task_id, stage)
                self._environment_leases[resolved_task_id] = lease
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
                    resolved_task_id, success=False, capture_snapshot=False)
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


        def _record_ready_stage(
            self: Any,
            task_id: str,
            stage: TaskReadyStage | str,
            **metadata: object,
        ) -> None:
            recorder = getattr(
                self.task_runtime, "record_ready_stage", None)
            if callable(recorder):
                recorder(task_id, stage, metadata=metadata)


        async def _acquire_workspace_lease(
            self: EnvironmentQueryHost,
            workspace: object,
            *,
            task_id: str,
            session_id: str,
            principal_id: str,
            environment_lease: EnvironmentLease,
        ) -> WorkspaceLeaseAcquisition:
            if self.workspace_store is None:
                raise RuntimeError("WorkspaceStore 未配置")
            state = None
            inspect = getattr(self.task_runtime, "inspect", None)
            if callable(inspect):
                try:
                    state = inspect(task_id)
                except (KeyError, RuntimeError):
                    state = None
            current_lease_id = str(
                getattr(workspace, "lease_id", "") or "")
            lease_expires_at = getattr(workspace, "lease_expires_at", None)
            now = time.time()
            mode = (
                WorkspaceLeaseAcquireMode.TAKEOVER_EXPIRED
                if (
                    current_lease_id
                    and lease_expires_at is not None
                    and float(lease_expires_at) <= now
                )
                else WorkspaceLeaseAcquireMode.HANDOFF
                if current_lease_id
                else WorkspaceLeaseAcquireMode.INITIAL
            )
            previous_task_id = str(
                getattr(workspace, "lease_task_id", "") or "")
            if (
                mode is WorkspaceLeaseAcquireMode.HANDOFF
                and previous_task_id != task_id
            ):
                # 上一个本地进程被中断/崩溃后，任务状态已终态、缺失或 lease
                # 已释放，但 workspace.json 里的 ProjectWorkspace lease 可能
                # 残留；此时新会话应能强制接管，而不是直接报 Handoff 冲突。
                old_state = None
                if previous_task_id and callable(inspect):
                    try:
                        old_state = inspect(previous_task_id)
                    except (KeyError, RuntimeError):
                        old_state = None
                old_status = getattr(old_state, "status", None)
                terminal = bool(getattr(old_status, "terminal", False)) or str(
                    getattr(old_status, "value", old_status) or ""
                ).lower() in {
                    "completed", "failed", "cancelled",
                    "timed_out", "interrupted",
                }
                if (
                    not previous_task_id
                    or old_state is None
                    or getattr(old_state, "lease", None) is None
                    or terminal
                ):
                    mode = WorkspaceLeaseAcquireMode.FORCE_PREEMPT
            state_lease = getattr(state, "lease", None)
            state_expires_at = float(
                getattr(state_lease, "expires_at", 0.0) or 0.0
            ) if state_lease is not None else 0.0
            workspace_lease = WorkspaceLease(
                lease_id="",
                workspace_id=str(
                    getattr(workspace, "workspace_id", "") or ""),
                task_id=task_id,
                session_id=session_id,
                principal_id=principal_id,
                mode=WorkspaceLeaseMode.EXCLUSIVE,
                acquire_mode=mode,
                base_generation=int(
                    getattr(workspace, "generation", 0) or 0),
                environment_id=environment_lease.instance.instance_id,
                execution_epoch=int(
                    getattr(state, "execution_epoch", 0) or 0),
                fence_token=str(getattr(state, "fence_token", "") or ""),
                expires_at=(
                    state_expires_at if state_expires_at > 0
                    else environment_lease.expires_at
                ),
            )
            acquisition: WorkspaceLeaseAcquisition | None = None
            try:
                acquire = getattr(self.workspace_store, "acquire_lease", None)
                if callable(acquire):
                    acquisition = cast(
                        WorkspaceLeaseAcquisition,
                        acquire(workspace_lease),
                    )
                else:
                    previous_environment_id = str(
                        getattr(workspace, "latest_environment_id", "") or "")
                    updated = self.workspace_store.record_lease(workspace_lease)
                    acquisition = WorkspaceLeaseAcquisition(
                        workspace=updated,
                        lease=workspace_lease,
                        previous_lease_id=current_lease_id,
                        previous_environment_id=(
                            previous_environment_id if current_lease_id else ""),
                        takeover=bool(
                            current_lease_id
                            and current_lease_id != workspace_lease.lease_id),
                        takeover_expired=(
                            mode is WorkspaceLeaseAcquireMode.TAKEOVER_EXPIRED),
                    )
                previous_environment_id = (
                    acquisition.previous_environment_id)
                if (
                    previous_environment_id
                    and previous_environment_id
                    != environment_lease.instance.instance_id
                ):
                    revoke = getattr(
                        self.environment_pool, "revoke_environment", None)
                    if callable(revoke):
                        await revoke(
                            previous_environment_id,
                            reason="workspace lease takeover",
                        )
                return acquisition
            except Exception:
                if acquisition is not None:
                    clear = getattr(self.workspace_store, "clear_lease", None)
                    if callable(clear):
                        try:
                            clear(
                                acquisition.workspace.workspace_id,
                                expected_lease_id=acquisition.lease.lease_id,
                                expected_generation=(
                                    acquisition.workspace.generation),
                                execution_epoch=(
                                    acquisition.lease.execution_epoch),
                                fence_token=acquisition.lease.fence_token,
                            )
                        except Exception:
                            pass
                releaser = getattr(self.environment_pool, "release", None)
                if callable(releaser):
                    try:
                        await releaser(
                            environment_lease,
                            success=False,
                            actor="runtime",
                            keep_for_reuse=False,
                        )
                    except Exception:
                        pass
                raise


        def _bind_workspace_fence_after_task_acquire(
            self: Any,
            state: object,
        ) -> None:
            if self.workspace_store is None:
                return
            task_id = str(getattr(state, "task_id", "") or "")
            execution_epoch = int(
                getattr(state, "execution_epoch", 0) or 0)
            fence_token = str(getattr(state, "fence_token", "") or "")
            if not task_id or not fence_token:
                return
            lease = self._environment_leases.get(task_id)
            if lease is None:
                return
            metadata = dict(lease.metadata)
            workspace_id = str(metadata.get("workspace_id") or "")
            workspace_lease_id = str(
                metadata.get("workspace_lease_id") or "")
            if not workspace_id or not workspace_lease_id:
                return
            bind = getattr(self.workspace_store, "bind_lease_fence", None)
            if not callable(bind):
                return
            state_lease = getattr(state, "lease", None)
            state_expires_at = float(
                getattr(state_lease, "expires_at", 0.0) or 0.0
            ) if state_lease is not None else 0.0
            workspace = bind(
                workspace_id,
                lease_id=workspace_lease_id,
                execution_epoch=execution_epoch,
                fence_token=fence_token,
                expires_at=(
                    state_expires_at if state_expires_at > 0
                    else lease.expires_at
                ),
            )
            updated_lease = replace(
                lease,
                metadata={
                    **metadata,
                    "workspace_generation": workspace.generation,
                    "execution_epoch": execution_epoch,
                    "fence_token": fence_token,
                },
            )
            self._environment_leases[task_id] = updated_lease
