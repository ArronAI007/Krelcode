"""Environment-bound query startup and completion bookkeeping."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, Optional, Protocol

from ...contracts.agent import AgentContract
from ...contracts.application import ApplicationRequest
from ...contracts.environment import EnvironmentInstance, EnvironmentSnapshotRef
from ...contracts.environment_runtime import (
    EnvironmentLease,
    EnvironmentLifecyclePort,
    EnvironmentLoadProfile,
)
from ...contracts.runtime import RuntimeSandboxBinding
from ...contracts.runtime import RuntimeIdentity
from ...contracts.task_lifecycle import TaskCancelMode, TaskContinuation
from ...contracts.workspace_runtime import (
    DependencySnapshot,
    ProjectWorkspaceStorePort,
    RestoreExpectation,
    SessionAffinity,
    WorkspaceMountPolicy,
    WorkspaceMountPort,
    WorkspaceLease,
    WorkspaceLeaseMode,
    workspace_id_for_scope,
)
from ...contracts.waiting import SuspendDecision
from ...core.messages import ImageRef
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
                },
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
                principal_id=principal_id,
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
            checker = getattr(self, "suspend_checker", None)
            blockers: tuple[str, ...] = ()
            if callable(checker):
                blockers = tuple(
                    str(item) for item in checker(task_id)
                    if str(item).strip()
                )
            decision = SuspendDecision(
                allowed=not blockers,
                blocking_resources=blockers,
                reason=(
                    "no blocking background work"
                    if not blockers
                    else "active background work prevents suspend"
                ),
            )
            setattr(self, "last_suspend_decision", decision)
            if not decision.allowed:
                return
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
                self.workspace_store.record_lease(WorkspaceLease(
                    lease_id="",
                    workspace_id=workspace_id,
                    task_id=task_id,
                    session_id=previous.session_id,
                    base_generation=workspace.generation,
                    principal_id=str(
                        previous.metadata.get("principal_id") or ""),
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
        dependency_snapshot_raw = lease.metadata.get("dependency_snapshot")
        dependency_snapshot = (
            DependencySnapshot.from_mapping(dependency_snapshot_raw)
            if isinstance(dependency_snapshot_raw, Mapping) else None
        )
        workspace = self.workspace_store.record_completion(
            workspace_id,
            environment_id=str(getattr(completion, "environment_id", "")),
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
        self._upsert_affinity(
            workspace,
            session_id=lease.session_id or self._session_id,
            principal_id=str(lease.metadata.get("principal_id") or ""),
            active_environment_id="",
            active_environment_lease_id="",
            active_workspace_lease_id="",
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
        put = getattr(self.affinity_store, "put", None)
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
        path=str(getattr(continuation, "snapshot_path", "") or ""),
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
