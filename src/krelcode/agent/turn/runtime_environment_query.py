"""Environment-bound query startup and completion bookkeeping."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, Optional, Protocol, cast

from ...contracts.agent import AgentContract
from ...contracts.architecture import ResourceKind, ResourceRef
from ...contracts.state_objects import ObjectReference
from ...contracts.checkpoint import CheckpointTrigger
from ...contracts.capacity import TaskReadyStage
from ...contracts.application import ApplicationRequest
from ...contracts.environment import EnvironmentInstance, EnvironmentSnapshotRef
from ...contracts.environment_runtime import (
    EnvironmentLease,
    EnvironmentLifecyclePort,
    EnvironmentLoadProfile,
)
from krelcode.contracts.identity import RuntimeSandboxBinding
from krelcode.contracts.identity import RuntimeIdentity
from ...contracts.task_lifecycle import TaskCancelMode
from krelcode.contracts.task_lifecycle import TaskContinuation
from krelcode.contracts.side_effects import SideEffectStatus
from ...contracts.workspace_runtime import (
    DependencySnapshot,
    ProjectWorkspaceStorePort,
    RestoreExpectation,
    SessionAffinity,
    WorkspaceMountPolicy,
    WorkspaceMountPort,
    WorkspaceLease,
    WorkspaceLeaseAcquireMode,
    WorkspaceLeaseAcquisition,
    WorkspaceLeaseMode,
    workspace_id_for_scope,
)
from ...contracts.waiting import (
    SuspendDecision,
    WaitExecutionDecision,
    WaitExecutionPolicy,
    WaitExecutionStrategy,
    WaitRecord,
    WaitSuspendResult,
)
from ...core.messages import ImageRef
from .wait_resume import WaitResumeVerifier
from .waiting_policy import decide_wait_execution
from .query import QuerySession


class EnvironmentQueryHost(Protocol):
    environment_lifecycle: Optional[EnvironmentLifecyclePort]
    environment_pool: Optional[object]
    workspace_store: Optional[ProjectWorkspaceStorePort]
    affinity_store: Optional[object]
    workspace_mount_port: Optional[WorkspaceMountPort]
    runtime_identity: RuntimeIdentity
    task_runtime: Optional[object]
    sandbox_binding: Optional[RuntimeSandboxBinding]
    _session_id: str
    _control_tasks: set[asyncio.Task[object]]
    _environment_leases: dict[str, EnvironmentLease]
    _suspended_environments: dict[str, EnvironmentLease]
    _environment_suspend_lock: asyncio.Lock
    _query: object | None
    _turn: object
    suspend_checker: Optional[object]
    last_suspend_decision: Optional[SuspendDecision]
    wait_policy: WaitExecutionPolicy
    wait_resume_verifier: Optional[WaitResumeVerifier]
    wait_store: object | None
    data_plane_port: object | None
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

    def _upsert_affinity(
        self,
        workspace: object,
        *,
        session_id: str,
        principal_id: str,
        active_environment_id: str,
        active_environment_lease_id: str,
        active_workspace_lease_id: str,
    ) -> None: ...

    async def _suspend_environment_for_waiting(
        self,
        task_id: str,
        wait: Mapping[str, object] | None = None,
    ) -> WaitSuspendResult: ...

    async def _resume_environment_from_waiting(
        self,
        task_id: str,
        record: WaitRecord | None = None,
    ) -> None: ...

    def _record_ready_stage(
        self,
        task_id: str,
        stage: str,
        **metadata: object,
    ) -> None: ...

    async def _acquire_workspace_lease(
        self,
        workspace: object,
        *,
        task_id: str,
        session_id: str,
        principal_id: str,
        environment_lease: EnvironmentLease,
    ) -> WorkspaceLeaseAcquisition: ...

    def _bind_workspace_fence_after_task_acquire(
        self,
        state: object,
    ) -> None: ...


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
            getattr(self.runtime_identity, "principal_id", "") or "")
        tenant_id = str(
            getattr(self.runtime_identity, "tenant_id", "")
            or getattr(self.runtime_identity, "organization_id", "")
            or metadata.get("tenant_id")
            or metadata.get("organization_id")
            or ""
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
                tenant_id=tenant_id,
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
                tenant_id=tenant_id,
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
                    "tenant_id": tenant_id,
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
                    "tenant_id": tenant_id,
                    "principal_id": principal_id,
                    "project_id": project_id,
                    "capability_grant": (
                        capability_grant.to_dict()
                        if capability_grant is not None else {}
                    ),
                },
            )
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
                    "tenant_id": tenant_id,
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
            mount_policies = _workspace_mount_policies(metadata)
            if mount_policies:
                mount = getattr(self.workspace_mount_port, "apply", None)
                if not callable(mount):
                    raise RuntimeError("WorkspaceMountPort 未配置")
                mount_results = mount(
                    lease.instance,
                    mount_policies,
                    principal_id=principal_id,
                    tenant_id=tenant_id,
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
                    self.workspace_store.clear_lease(
                        workspace_id,
                        expected_lease_id=str(
                            suspended.metadata.get(
                                "workspace_lease_id") or ""),
                        expected_generation=int(str(
                            suspended.metadata.get(
                                "workspace_generation") or 0)),
                        execution_epoch=int(str(
                            suspended.metadata.get(
                                "execution_epoch") or 0)),
                        fence_token=str(
                            suspended.metadata.get("fence_token") or ""),
                    )
            return
        await self._finish_environment_lease(lease, success=success)

    async def _suspend_environment_for_waiting(
        self: Any,
        task_id: str,
        wait: Mapping[str, object] | None = None,
    ) -> WaitSuspendResult:
        lease = self._environment_leases.get(task_id)
        if lease is None:
            decision = decide_wait_execution(
                self.wait_policy,
                wait_kind=str((wait or {}).get("kind") or "external_event"),
                deadline_at=None,
                now=time.time(),
                capabilities=None,
            )
            return WaitSuspendResult(
                decision=decision,
                suspended=False,
                evidence={"reason": "environment lease not found"},
            )
        async with self._environment_suspend_lock:
            checker = getattr(self, "suspend_checker", None)
            blockers: tuple[str, ...] = ()
            if callable(checker):
                blockers = tuple(
                    str(item) for item in checker(task_id)
                    if str(item).strip()
                )
            state = None
            inspect = getattr(self.task_runtime, "inspect", None)
            if callable(inspect):
                try:
                    state = inspect(task_id)
                except (KeyError, RuntimeError):
                    state = None
            unconfirmed_side_effects = _unconfirmed_side_effect_ids(state)
            raw_deadline = (wait or {}).get("deadline_at")
            deadline_at = (
                float(str(raw_deadline))
                if raw_deadline is not None else None
            )
            decision = decide_wait_execution(
                self.wait_policy,
                wait_kind=str(
                    (wait or {}).get("kind")
                    or getattr(state, "wait_kind", "")
                    or "external_event"
                ),
                deadline_at=deadline_at,
                now=time.time(),
                capabilities=lease.instance.capabilities,
                blocking_resources=blockers,
                unconfirmed_side_effects=unconfirmed_side_effects,
            )
            suspend_decision = SuspendDecision(
                allowed=decision.allowed_to_suspend,
                strategy=decision.strategy,
                blocking_resources=blockers,
                reason=decision.reason,
                metadata=decision.to_dict(),
            )
            setattr(self, "last_suspend_decision", suspend_decision)
            if not decision.allowed_to_suspend:
                return WaitSuspendResult(
                    decision=decision,
                    suspended=False,
                )
            if decision.strategy is WaitExecutionStrategy.SHALLOW_SUSPEND:
                resume = getattr(
                    self.environment_pool, "pause_environment", None)
                if not callable(resume):
                    resume = getattr(
                        getattr(self.environment_pool, "provisioner", None),
                        "pause_environment",
                        None,
                    )
                if not callable(resume):
                    return WaitSuspendResult(
                        decision=_running_fallback(
                            decision, "shallow resume adapter not configured"),
                        suspended=False,
                    )
                try:
                    paused = bool(await resume(
                        lease.instance.instance_id))
                except Exception as exc:
                    return WaitSuspendResult(
                        decision=_running_fallback(
                            decision,
                            f"process pause failed: "
                            f"{type(exc).__name__}: {exc}",
                        ),
                        suspended=False,
                    )
                if not paused:
                    return WaitSuspendResult(
                        decision=_running_fallback(
                            decision, "backend refused process pause"),
                        suspended=False,
                    )
                self._environment_leases.pop(task_id, None)
                self._suspended_environments[task_id] = lease
                return WaitSuspendResult(
                    decision=decision,
                    suspended=True,
                    evidence={
                        "strategy": WaitExecutionStrategy(
                            decision.strategy).value,
                        "process_paused": True,
                    },
                )
            self._environment_leases.pop(task_id, None)
            self._suspended_environments[task_id] = lease
            snapshot = None
            snapshotter = getattr(self.environment_pool, "snapshot", None)
            if not callable(snapshotter):
                self._suspended_environments.pop(task_id, None)
                self._environment_leases[task_id] = lease
                return WaitSuspendResult(
                    decision=_running_fallback(
                        decision, "durable snapshot adapter not configured"),
                    suspended=False,
                )
            try:
                snapshot = await snapshotter(
                    lease,
                    purpose="wait_suspend",
                    created_by="wait-execution-policy",
                    dependency_lock_digest=str(
                        lease.metadata.get(
                            "dependency_lock_digest") or ""),
                    external_state={
                        "strategy": WaitExecutionStrategy(
                            decision.strategy).value,
                        "wait_kind": str((wait or {}).get("kind") or ""),
                    },
                )
            except Exception as exc:
                self._suspended_environments.pop(task_id, None)
                self._environment_leases[task_id] = lease
                return WaitSuspendResult(
                    decision=_running_fallback(
                        decision,
                        f"wait snapshot failed: "
                        f"{type(exc).__name__}: {exc}",
                    ),
                    suspended=False,
                )
            try:
                release = getattr(self.environment_pool, "release", None)
                if callable(release):
                    completion = await release(
                        lease,
                        success=True,
                        actor="wait-suspend",
                        keep_for_reuse=False,
                        capture_snapshot=False,
                    )
                else:
                    assert self.environment_lifecycle is not None
                    completion = await self.environment_lifecycle.finish(
                        lease,
                        success=True,
                        actor="wait-suspend",
                        capture_snapshot=False,
                    )
            except Exception:
                self._suspended_environments.pop(task_id, None)
                raise
            if snapshot is not None:
                completion = replace(completion, snapshot_ref=snapshot)
            self._record_workspace_completion(lease, completion)
            evidence = {
                "strategy": WaitExecutionStrategy(
                    decision.strategy).value,
                "snapshot_id": (
                    snapshot.snapshot_id if snapshot is not None else ""),
                "snapshot_digest": (
                    snapshot.workspace_digest
                    if snapshot is not None else ""),
                "snapshot_path": (
                    snapshot.path if snapshot is not None else ""),
                "environment_id": lease.instance.instance_id,
                "external_state_policy_digest": str(
                    lease.metadata.get(
                        "external_state_policy_digest") or ""),
                "unconfirmed_side_effects": list(
                    decision.unconfirmed_side_effects),
            }
            return WaitSuspendResult(
                decision=decision,
                suspended=True,
                snapshot_id=evidence["snapshot_id"],
                snapshot_digest=evidence["snapshot_digest"],
                evidence=evidence,
            )

    async def _resume_environment_from_waiting(
        self: Any,
        task_id: str,
        record: WaitRecord | None = None,
    ) -> None:
        async with self._environment_suspend_lock:
            previous = self._suspended_environments.pop(task_id, None)
            if previous is None:
                return
            if task_id in self._environment_leases:
                return
            if record is None:
                find_pending = getattr(
                    self.wait_store, "find_pending", None)
                if callable(find_pending):
                    pending = find_pending(task_id=task_id)
                    record = pending[0] if pending else None
            strategy = (
                record.strategy
                if record is not None
                else WaitExecutionStrategy.DEEP_SUSPEND
            )
            workspace_id = str(
                previous.metadata.get("workspace_id") or "")
            workspace_continuation = None
            if self.workspace_store is not None and workspace_id:
                workspace = self.workspace_store.get(workspace_id)
                if workspace is not None:
                    workspace_continuation = workspace.latest_continuation
            if strategy is WaitExecutionStrategy.SHALLOW_SUSPEND:
                resume_environment = getattr(
                    self.environment_pool, "resume_environment", None)
                if not callable(resume_environment):
                    resume_environment = getattr(
                        getattr(self.environment_pool, "provisioner", None),
                        "resume_environment",
                        None,
                    )
                if not callable(resume_environment):
                    raise RuntimeError(
                        "浅休眠恢复适配器未配置")
                instance = await resume_environment(
                    previous.instance.instance_id)
                lease = replace(
                    previous,
                    instance=instance,
                    metadata={
                        **dict(previous.metadata),
                        **dict(instance.metadata),
                    },
                )
                self._environment_leases[task_id] = lease
                await self.environment_lifecycle.bind_environment(instance)
                await self._verify_wait_resume(
                    record, lease, workspace_continuation)
                bind = getattr(self._turn, "bind_environment", None)
                if callable(bind):
                    bind(lease.instance)
                return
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
                    metadata={
                        **dict(previous.metadata),
                        "workspace_id": workspace_id,
                    },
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
            self._environment_leases[task_id] = lease
            try:
                await self._verify_wait_resume(
                    record, lease, workspace_continuation)
            except Exception:
                self._environment_leases.pop(task_id, None)
                await self._finish_environment_lease(
                    lease, success=False)
                raise
            mount_policies = _workspace_mount_policies(
                previous.contract.metadata)
            if mount_policies:
                mount = getattr(self.workspace_mount_port, "apply", None)
                if not callable(mount):
                    raise RuntimeError("WorkspaceMountPort 未配置")
                mount_results = mount(
                    lease.instance,
                    mount_policies,
                    principal_id=str(
                        previous.metadata.get("principal_id") or ""),
                    tenant_id=str(
                        previous.metadata.get("tenant_id") or ""),
                    project_id=str(
                        previous.metadata.get("project_id") or ""),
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
            if self.workspace_store is not None and workspace_id:
                workspace = self.workspace_store.get_or_create(workspace_id)
                acquisition = await self._acquire_workspace_lease(
                    workspace,
                    task_id=task_id,
                    session_id=previous.session_id,
                    principal_id=str(
                        previous.metadata.get("principal_id") or ""),
                    environment_lease=lease,
                )
                lease = replace(
                    lease,
                    metadata={
                        **dict(lease.metadata),
                        "workspace_id": acquisition.workspace.workspace_id,
                        "workspace_lease_id": acquisition.lease.lease_id,
                        "workspace_generation": (
                            acquisition.workspace.generation),
                        "execution_epoch": (
                            acquisition.lease.execution_epoch),
                        "fence_token": acquisition.lease.fence_token,
                    },
                )
            self._environment_leases[task_id] = lease
            bind = getattr(self._turn, "bind_environment", None)
            if callable(bind):
                bind(lease.instance)

    async def _verify_wait_resume(
        self: Any,
        record: WaitRecord | None,
        lease: EnvironmentLease,
        continuation: object | None,
    ) -> None:
        verifier = getattr(self, "wait_resume_verifier", None)
        if record is None or verifier is None:
            return
        result = await verifier.verify(record, lease, continuation)
        update = getattr(self.wait_store, "update", None)
        if callable(update):
            update(replace(
                record,
                environment_evidence={
                    **dict(record.environment_evidence),
                    "resume_probe": result.to_dict(),
                },
            ))
        if not result.allowed:
            failed = [
                item.name for item in result.checks
                if item.required and not item.passed
            ]
            raise RuntimeError(
                "等待恢复探针失败: " + ", ".join(failed))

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
        dependency_snapshot_raw = lease.metadata.get("dependency_snapshot")
        dependency_snapshot = (
            DependencySnapshot.from_mapping(dependency_snapshot_raw)
            if (
                isinstance(dependency_snapshot_raw, Mapping)
                and dependency_snapshot_raw.get("snapshot_id")
            ) else None
        )
        workspace = self.workspace_store.record_completion(
            workspace_id,
            environment_id=str(getattr(completion, "environment_id", "")),
            expected_lease_id=str(
                lease.metadata.get("workspace_lease_id") or ""),
            expected_generation=int(str(
                lease.metadata.get("workspace_generation") or 0)),
            execution_epoch=int(str(
                lease.metadata.get("execution_epoch") or 0)),
            fence_token=str(lease.metadata.get("fence_token") or ""),
            snapshot=(
                snapshot.to_dict()
                if isinstance(snapshot, EnvironmentSnapshotRef) else None
            ),
            dependency_layer_id=str(
                lease.metadata.get("dependency_layer_id") or ""),
            dependency_snapshot=dependency_snapshot,
            image_digest=str(lease.metadata.get("image_digest") or ""),
            service_refs=_string_tuple(lease.metadata.get("service_refs")),
            browser_state_ref=str(
                lease.metadata.get("browser_state_ref") or ""),
        )
        snapshot_id = (
            str(getattr(snapshot, "snapshot_id", "") or "")
            if isinstance(snapshot, EnvironmentSnapshotRef) else "")
        artifact_ref_ids: list[str] = []
        evidence_ref_ids: list[str] = []
        reference_registry = getattr(
            self, "object_reference_registry", None)
        add_reference = getattr(reference_registry, "add", None)
        update_pointer = getattr(
            self.task_runtime, "update_state_pointer", None)
        if callable(update_pointer) and lease.task_id:
            update_pointer(
                lease.task_id,
                workspace_id=workspace.workspace_id,
                workspace_generation=workspace.generation,
                workspace_snapshot_id=(
                    workspace.latest_continuation.snapshot_id
                    if workspace.latest_continuation is not None else ""),
            )
        put_resource = getattr(
            getattr(self, "data_plane_port", None), "put", None)
        if callable(put_resource):
            put_resource(ResourceRef(
                ref_id="",
                kind=ResourceKind.WORKSPACE,
                stable_id=workspace.workspace_id,
                version=str(workspace.generation),
                generation=workspace.generation,
                uri=f"workspace:{workspace.workspace_id}",
                task_id=lease.task_id,
                tenant_id=workspace.tenant_id,
                owner_principal_id=workspace.owner_principal_id,
                storage_backend="workspace_store",
                retention=workspace.retention,
                metadata={
                    "environment_id": str(
                        getattr(completion, "environment_id", "")),
                    "snapshot_id": (
                        snapshot.snapshot_id
                        if isinstance(snapshot, EnvironmentSnapshotRef)
                        else ""),
                },
            ))
            manifest_id = str(
                getattr(completion, "workspace_manifest_id", "") or "")
            if manifest_id:
                put_resource(ResourceRef(
                    ref_id="",
                    kind=ResourceKind.EVIDENCE,
                    stable_id=manifest_id,
                    uri=str(
                        getattr(
                            completion, "workspace_manifest_path", "") or ""),
                    task_id=lease.task_id,
                    tenant_id=workspace.tenant_id,
                    owner_principal_id=workspace.owner_principal_id,
                    storage_backend="workspace_manifest",
                    content_type="application/json",
                    retention=workspace.retention,
                    metadata={
                        "evidence_type": "workspace_manifest",
                        "environment_id": str(
                            getattr(completion, "environment_id", "")),
                    },
                ))
                evidence_ref_ids.append(manifest_id)
                if callable(add_reference):
                    add_reference(ObjectReference(
                        reference_id="",
                        source_object_id=lease.task_id,
                        target_object_id=manifest_id,
                        reference_type="task_evidence",
                        created_by_task=lease.task_id,
                    ))
            artifacts = getattr(completion, "artifacts", ())
            for artifact in artifacts:
                artifact_id = str(
                    getattr(artifact, "artifact_id", "")
                    or getattr(artifact, "id", "")
                    or "")
                if not artifact_id:
                    continue
                put_resource(ResourceRef(
                    ref_id="",
                    kind=ResourceKind.ARTIFACT,
                    stable_id=artifact_id,
                    version=str(getattr(artifact, "version", "") or ""),
                    digest=str(getattr(artifact, "digest", "") or ""),
                    uri=str(
                        getattr(artifact, "uri", "")
                        or getattr(artifact, "path", "")
                        or ""),
                    task_id=lease.task_id,
                    tenant_id=workspace.tenant_id,
                    owner_principal_id=workspace.owner_principal_id,
                    storage_backend="artifact_store",
                    content_type=str(
                        getattr(artifact, "content_type", "") or ""),
                    retention=workspace.retention,
                ))
                artifact_ref_ids.append(artifact_id)
                if callable(add_reference):
                    add_reference(ObjectReference(
                        reference_id="",
                        source_object_id=lease.task_id,
                        target_object_id=artifact_id,
                        reference_type="task_artifact",
                        created_by_task=lease.task_id,
                    ))
            if callable(add_reference):
                add_reference(ObjectReference(
                    reference_id="",
                    source_object_id=lease.task_id,
                    target_object_id=workspace.workspace_id,
                    reference_type="task_workspace",
                    created_by_task=lease.task_id,
                ))
                if snapshot_id:
                    add_reference(ObjectReference(
                        reference_id="",
                        source_object_id=workspace.workspace_id,
                        target_object_id=snapshot_id,
                        reference_type="workspace_snapshot",
                        strong=True,
                        created_by_task=lease.task_id,
                    ))
                    add_reference(ObjectReference(
                        reference_id="",
                        source_object_id=lease.task_id,
                        target_object_id=snapshot_id,
                        reference_type="task_workspace_snapshot",
                        strong=True,
                        created_by_task=lease.task_id,
                    ))
            record_workspace_state = getattr(
                self.task_runtime, "record_workspace_state", None)
            if callable(record_workspace_state) and lease.task_id:
                record_workspace_state(
                    lease.task_id,
                    workspace_generation=workspace.generation,
                    workspace_snapshot_id=(
                        workspace.latest_continuation.snapshot_id
                        if workspace.latest_continuation is not None else ""),
                    artifact_refs=tuple(artifact_ref_ids),
                    evidence_refs=tuple(evidence_ref_ids),
                )
            elif callable(update_pointer) and lease.task_id:
                update_pointer(
                    lease.task_id,
                    workspace_generation=workspace.generation,
                    workspace_snapshot_id=(
                        workspace.latest_continuation.snapshot_id
                        if workspace.latest_continuation is not None else ""),
                    artifact_refs=tuple(artifact_ref_ids),
                    evidence_refs=tuple(evidence_ref_ids),
                )
        self._upsert_affinity(
            workspace,
            session_id=lease.session_id or self._session_id,
            principal_id=str(lease.metadata.get("principal_id") or ""),
            active_environment_id="",
            active_environment_lease_id="",
            active_workspace_lease_id="",
        )
        record_continuation = (
            getattr(self.task_runtime, "record_continuation", None)
            if self.task_runtime is not None else None
        )
        terminal_task = False
        terminal_state = None
        inspect_terminal = getattr(self.task_runtime, "inspect", None)
        if callable(inspect_terminal):
            try:
                terminal_state = inspect_terminal(lease.task_id)
                terminal_task = bool(
                    getattr(terminal_state.status, "terminal", False))
            except (KeyError, RuntimeError):
                terminal_task = False
        if (
            not terminal_task
            and
            workspace.latest_continuation is not None
            and callable(record_continuation)
            and lease.task_id
        ):
            try:
                if terminal_state is not None:
                    continuation = getattr(
                        terminal_state, "continuation", None)
                    if continuation is not None:
                        record_continuation(
                            lease.task_id,
                            replace(
                                continuation,
                                workspace_continuation=(
                                    workspace.latest_continuation),
                            ),
                        )
            except (KeyError, RuntimeError, TypeError, ValueError):
                pass
        checkpoint = getattr(
            self.task_runtime, "request_checkpoint", None)
        if callable(checkpoint) and lease.task_id and not terminal_task:
            checkpoint(
                lease.task_id,
                CheckpointTrigger.WORKSPACE_CHANGE,
                reason="workspace completion recorded",
                metadata={
                    "workspace_id": workspace.workspace_id,
                    "workspace_generation": workspace.generation,
                    "workspace_snapshot_id": (
                        workspace.latest_continuation.snapshot_id
                        if workspace.latest_continuation is not None else ""),
                    "artifact_count": len(artifact_ref_ids),
                    "evidence_count": len(evidence_ref_ids),
                },
            )

    def _upsert_affinity(
        self: EnvironmentQueryHost,
        workspace: object,
        *,
        session_id: str,
        principal_id: str,
        active_environment_id: str,
        active_environment_lease_id: str,
        active_workspace_lease_id: str,
    ) -> None:
        put = getattr(
            getattr(self, "affinity_store", None), "put", None)
        if not callable(put) or not session_id:
            return
        latest = getattr(workspace, "latest_continuation", None)
        try:
            put(SessionAffinity(
                session_id=session_id,
                workspace_id=str(getattr(workspace, "workspace_id", "")),
                principal_id=principal_id,
                tenant_id=str(getattr(workspace, "tenant_id", "")),
                project_id=str(getattr(workspace, "project_id", "")),
                active_environment_id=active_environment_id,
                active_environment_lease_id=active_environment_lease_id,
                active_workspace_lease_id=active_workspace_lease_id,
                current_generation=int(
                    getattr(workspace, "generation", 0) or 0),
                current_snapshot_id=str(
                    getattr(latest, "snapshot_id", "") or ""),
            ))
        except (TypeError, ValueError):
            return


def _restore_expectation(
    workspace: object,
    continuation: object | None,
    metadata: Mapping[str, object],
) -> RestoreExpectation:
    snapshot_id = str(
        getattr(continuation, "snapshot_id", "") or "")
    if not snapshot_id:
        raise RuntimeError(
            "恢复已有 ProjectWorkspace 需要 Snapshot，拒绝使用空工作区")
    dependency_snapshot = getattr(
        continuation, "dependency_snapshot", None)
    required_mounts = tuple(
        policy.mount_id
        for policy in _workspace_mount_policies(metadata)
        if policy.required
    )
    required_files = _string_tuple(
        metadata.get("restore_required_files"))
    return RestoreExpectation(
        workspace_id=str(getattr(workspace, "workspace_id", "")),
        minimum_generation=int(getattr(workspace, "generation", 0) or 0),
        required_mount_ids=required_mounts,
        required_files=required_files,
        dependency_snapshot=dependency_snapshot,
    )


def _validate_restore_expectation(
    expectation: RestoreExpectation,
    instance: EnvironmentInstance,
    lease_metadata: Mapping[str, object],
) -> None:
    root = Path(instance.workspace_root)
    if expectation.require_manifest and not (
        root / "workspace.manifest.json"
    ).is_file():
        raise RuntimeError(
            f"恢复工作区缺少 Manifest: {expectation.workspace_id}")
    for relative in expectation.required_files:
        if not (root / relative).exists():
            raise RuntimeError(
                f"恢复工作区缺少必需文件: {relative}")
    raw_mounts = lease_metadata.get("workspace_mounts", ())
    mounts = raw_mounts if isinstance(raw_mounts, (list, tuple)) else ()
    mounted_ids = {
        str(item.get("mount_id") or "")
        for item in mounts
        if isinstance(item, Mapping)
    }
    missing_mounts = sorted(
        set(expectation.required_mount_ids) - mounted_ids)
    if missing_mounts:
        raise RuntimeError(
            "恢复工作区缺少必需挂载: " + ", ".join(missing_mounts))
    expected_layer = (
        expectation.dependency_snapshot.layer_id
        if expectation.dependency_snapshot is not None else ""
    )
    actual_layer = str(lease_metadata.get("dependency_layer_id") or "")
    if expected_layer and actual_layer and expected_layer != actual_layer:
        raise RuntimeError("恢复工作区依赖层不匹配")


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
        workspace_digest=str(
            getattr(continuation, "snapshot_workspace_digest", "") or ""),
        path=str(getattr(continuation, "snapshot_path", "") or ""),
        workspace_layers=(
            dict(getattr(continuation, "workspace_layers", {}))
            if isinstance(
                getattr(continuation, "workspace_layers", {}), Mapping
            ) else {}
        ),
    )


def _unconfirmed_side_effect_ids(state: object | None) -> tuple[str, ...]:
    if state is None:
        return ()
    output: list[str] = []
    for item in getattr(state, "side_effects", ()):
        try:
            status = SideEffectStatus(getattr(item, "status", ""))
        except ValueError:
            output.append(str(getattr(item, "effect_id", "") or ""))
            continue
        if status in {
            SideEffectStatus.PENDING,
            SideEffectStatus.UNKNOWN,
            SideEffectStatus.COMPENSATION_FAILED,
        }:
            output.append(str(getattr(item, "effect_id", "") or ""))
    return tuple(item for item in output if item)


def _running_fallback(
    decision: WaitExecutionDecision,
    reason: str,
) -> WaitExecutionDecision:
    return WaitExecutionDecision(
        strategy=WaitExecutionStrategy.RUNNING,
        allowed_to_suspend=False,
        reason=reason,
        expected_wait_seconds=decision.expected_wait_seconds,
        keep_cost=decision.keep_cost,
        suspend_cost=decision.suspend_cost,
        blocking_resources=decision.blocking_resources,
        unconfirmed_side_effects=decision.unconfirmed_side_effects,
        metadata={
            **dict(decision.metadata),
            "fallback_from": WaitExecutionStrategy(
                decision.strategy).value,
        },
    )


def _string_tuple(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(str(item) for item in value)
    return ()


def _workspace_mount_policies(
    metadata: Mapping[str, object],
) -> tuple[WorkspaceMountPolicy, ...]:
    raw = metadata.get("workspace_mounts")
    if not isinstance(raw, (list, tuple)):
        return ()
    policies: list[WorkspaceMountPolicy] = []
    for item in raw:
        if isinstance(item, Mapping):
            try:
                policies.append(WorkspaceMountPolicy.from_mapping(item))
            except (TypeError, ValueError):
                continue
        elif isinstance(item, WorkspaceMountPolicy):
            policies.append(item)
    return tuple(policies)


__all__ = ["EnvironmentQueryHost", "EnvironmentQueryMixin"]
