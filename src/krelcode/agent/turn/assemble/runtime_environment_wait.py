"""Environment suspension and resumption around a wait record."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type"

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any, Mapping
from ....contracts.environment_runtime import EnvironmentLease
from krelcode.contracts.workspace_ports import WorkspaceMountPort
from ....contracts.waiting import (
    SuspendDecision,
    WaitExecutionStrategy,
    WaitRecord,
    WaitSuspendResult,
)
from ..tool.waiting_policy import decide_wait_execution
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


class EnvironmentWaitMixin:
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
