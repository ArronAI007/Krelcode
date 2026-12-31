"""Host protocol and shared helpers for environment-bound turn phases.

The environment side of a turn spans three phases (prepare, wait, finish);
they share one host contract, so the protocol and its pure helpers live here
and each phase mixin imports them.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, Optional, Protocol, cast
from krelcode.contracts.agent import AgentContract
from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.environment import EnvironmentInstance, EnvironmentSnapshotRef
from krelcode.contracts.environment_runtime import EnvironmentLease, EnvironmentLifecyclePort
from krelcode.contracts.identity import RuntimeSandboxBinding
from krelcode.contracts.identity import RuntimeIdentity
from krelcode.contracts.task_lifecycle import TaskCancelMode
from krelcode.contracts.task_lifecycle import TaskContinuation
from krelcode.contracts.side_effects import SideEffectStatus
from krelcode.contracts.workspace_lifecycle import RestoreExpectation, WorkspaceLeaseAcquisition
from krelcode.contracts.workspace_ports import ProjectWorkspaceStorePort, WorkspaceMountPort
from krelcode.contracts.workspace_runtime import WorkspaceMountPolicy
from krelcode.contracts.waiting import SuspendDecision, WaitExecutionDecision, WaitExecutionPolicy, WaitExecutionStrategy, WaitRecord, WaitSuspendResult
from krelcode.core.messages import ImageRef
from ..tool.wait_resume import WaitResumeVerifier
from ..entry.query import QuerySession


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
        *,
        capture_snapshot: bool | None = None,
    ) -> None: ...

    async def _finish_environment_for_task(
        self,
        task_id: str,
        success: bool,
        *,
        capture_snapshot: bool | None = None,
    ) -> None: ...

    def _clear_workspace_lease(
        self,
        lease: EnvironmentLease,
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


__all__ = ["EnvironmentQueryHost"]
