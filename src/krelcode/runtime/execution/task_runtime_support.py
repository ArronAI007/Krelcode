"""Small helpers and submission/lifecycle mixins for the task runtime."""

# mypy: disable-error-code="arg-type,attr-defined,assignment,has-type,no-any-return,misc,override"

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import replace
from typing import Any, Mapping, Optional, cast

from krelcode.contracts.capacity import (
    CapacityDecision,
    CapacityReasonCode,
    TaskReadyStage,
    TaskSchedulingClass,
)
from krelcode.contracts.environment_models import MountMode, NetworkMode
from krelcode.contracts.isolation import TaskCapabilityGrant
from krelcode.contracts.loop import WaitCondition, WaitKind
from krelcode.contracts.memory_governance import MemoryAccessGrant
from krelcode.contracts.runtime_ports import (
    RuntimeTaskExecutorPort,
    RuntimeTaskHandle,
)
from krelcode.contracts.runtime_state import (
    RuntimeLease,
    RuntimeTaskState,
    RuntimeTaskStatus,
    validate_task_status_transition,
)
from krelcode.contracts.runtime_task import (
    RuntimeTask,
    TaskPriority,
    TaskSubmission,
)
from krelcode.contracts.side_effects import SideEffectStatus
from krelcode.contracts.state_objects import CrossStoreCommitPlan
from krelcode.contracts.task_errors import (
    RuntimeCapacityExceeded,
    RuntimeStateCommitError,
    RuntimeTaskConflict,
)
from krelcode.contracts.task_lifecycle import (
    TaskEventCursor,
    TaskRecoveryCheck,
    TaskRecoveryDecision,
    TaskStatusTransition,
)
from krelcode.contracts.task_lifecycle_derivation import classify_task_error
from krelcode.contracts.waiting import (
    WaitRecord,
    WaitRecordStatus,
    WaitRecordStorePort,
    WaitTimeoutAction,
    WakeEvent,
)

from .capacity_counts import count_states
from .task_handle import LocalRuntimeTaskHandle
from .task_identity import task_request_digest


def _capability_grant_for_task(
    task_id: str,
    task: RuntimeTask,
) -> TaskCapabilityGrant | None:
    contract = task.sandbox.environment
    if contract is None:
        return None
    required_features = contract.metadata.get("required_features", ())
    features = {
        str(item) for item in required_features
        if str(item).strip()
    } if isinstance(
        required_features, (list, tuple, set, frozenset)
    ) else set()
    devices = contract.metadata.get("required_devices", ())
    raw_memory_access = contract.metadata.get("memory_access")
    memory_access = (
        MemoryAccessGrant.from_mapping(raw_memory_access)
        if isinstance(raw_memory_access, Mapping) else None
    )
    return TaskCapabilityGrant(
        grant_id="",
        task_id=task_id,
        tenant_id=task.identity.tenant_id,
        network_domains=contract.network.allowed_domains,
        mount_ids=tuple(
            str(item.metadata.get("mount_id") or item.target)
            for item in contract.mounts
        ),
        secret_names=tuple(item.name for item in contract.secrets),
        package_install=bool(contract.packages),
        browser="browser" in features,
        devices=(
            tuple(str(item) for item in devices)
            if isinstance(devices, (list, tuple, set, frozenset))
            else ()
        ),
        read_roots=(
            str(task.sandbox.metadata.get("workspace_root") or ""),
        ),
        write_roots=tuple(
            item.target for item in contract.mounts
            if MountMode(item.mode) is MountMode.READ_WRITE
        ),
        require_network_enforcement=bool(
            contract.network.require_enforcement
            or contract.metadata.get("require_network_enforcement")
            or NetworkMode(contract.network.mode) is NetworkMode.DENY
        ),
        require_domain_acl_enforcement=bool(
            contract.metadata.get("require_domain_acl_enforcement")
            or (
                NetworkMode(contract.network.mode) is NetworkMode.ALLOWLIST
                and contract.network.require_enforcement
            )
        ),
        require_secret_isolation=bool(
            contract.secrets
            or contract.metadata.get("require_secret_isolation")
        ),
        require_minimum_isolation=str(
            contract.metadata.get("minimum_isolation") or ""),
        memory_access=memory_access,
        metadata={
            **dict(task.attribution.to_dict()),
            "agent_id": task.attribution.agent_id,
            "project_id": task.attribution.project_id,
            "workload_id": task.attribution.workload_id,
        },
    )


def _wait_resume_budget_check(
    task: RuntimeTask,
    state: RuntimeTaskState,
) -> TaskRecoveryCheck:
    continuation = state.continuation or task.continuation
    budget = (
        continuation.remaining_budget
        if continuation is not None
        else task.application.budget
    )
    exhausted = [
        name for name in (
            "max_steps",
            "max_tokens",
            "max_cost_usd",
            "max_tool_calls",
            "max_subagents",
            "max_high_risk_actions",
        )
        if (
            getattr(budget, name, None) is not None
            and float(getattr(budget, name)) <= 0
        )
    ]
    now = time.time()
    deadline_exhausted = (
        state.deadline_at is not None
        and state.deadline_at <= now
    )
    passed = not exhausted and not deadline_exhausted
    return TaskRecoveryCheck(
        code="wait.budget_revalidation",
        passed=passed,
        reason=(
            ""
            if passed
            else (
                "task deadline exhausted"
                if deadline_exhausted
                else "task budget exhausted: " + ", ".join(exhausted)
            )
        ),
        evidence={
            "exhausted_dimensions": exhausted,
            "deadline_at": state.deadline_at,
        },
    )


class TaskSubmissionMixin:
    """Task submission, queueing and scheduling helpers for ``LocalTaskRuntime``."""

    def submit(
        self,
        task: RuntimeTask,
        executor: RuntimeTaskExecutorPort,
    ) -> RuntimeTaskHandle:
        submitted_at = time.time()
        if self._closed:
            raise RuntimeCapacityExceeded(CapacityDecision(
                decision_id="",
                allowed=False,
                reason_code=CapacityReasonCode.CLOSED,
                task_id=task.task_id,
                tenant_id=task.identity.tenant_id,
                limiting_resource="runtime",
            ))
        counts = count_states(self._states.values(), self._task_specs)
        queued, active = counts.queued, counts.active_total
        if task.idempotency_key:
            existing_id = self._idempotency.get(task.idempotency_key)
            if existing_id is not None:
                existing_handle = self._handles.get(existing_id)
                existing_task = self._task_specs.get(existing_id)
                if existing_handle is None:
                    raise RuntimeTaskConflict(
                        "idempotency_key 已映射到不可用 task")
                if (
                    existing_task is not None
                    and task_request_digest(existing_task)
                    != task_request_digest(task)
                ):
                    raise RuntimeTaskConflict(
                        "idempotency_key 已用于不同的 task payload")
                return existing_handle
        if task.task_id:
            task_id = task.task_id
        else:
            while True:
                task_id = f"task-{next(self._counter)}"
                if task_id not in self._task_specs:
                    break
        existing_task = self._task_specs.get(task_id)
        if existing_task is not None:
            if (
                task.idempotency_key
                and existing_task.idempotency_key == task.idempotency_key
            ):
                handle = self._handles.get(task_id)
                if handle is not None:
                    return handle
            raise RuntimeTaskConflict(
                f"task_id 已存在且 idempotency_key 不一致: {task_id}")
        scheduling_class = self._scheduling_class(task)
        queue_wait_p95_ms, queue_wait_p99_ms = (
            self._fair_scheduler.wait_percentiles())
        decision = self.capacity.admit(
            task_id=task_id,
            tenant_id=task.identity.tenant_id,
            active=active,
            queued=queued,
            ready=0,
            submitted_at=submitted_at,
            scheduling_class=scheduling_class,
            queue_wait_p95_ms=queue_wait_p95_ms,
            queue_wait_p99_ms=queue_wait_p99_ms,
        )
        if not decision.allowed:
            raise RuntimeCapacityExceeded(decision)
        root_task_id = (
            task.root_task_id
            or (
                self._task_specs[task.parent_task_id].root_task_id
                if task.parent_task_id in self._task_specs
                else task_id
            )
        )
        task = replace(
            task,
            task_id=task_id,
            runtime_execution_id=task_id,
            root_task_id=root_task_id,
            creator=task.creator or task.identity.principal_id,
            executor=task.executor or self.owner,
            attribution=task.attribution.merged(
                task_id=task.business_task_id,
                business_task_id=task.business_task_id,
                runtime_execution_id=task_id,
                attribution_status=task.attribution_status,
            ),
        )
        self._task_specs[task_id] = task
        self._executors[task_id] = executor
        self._completions[task_id] = (
            asyncio.get_running_loop().create_future())
        self._states[task_id] = self._new_queued_state(task_id, task)
        self._register_task_catalog_objects(self._states[task_id], task)
        self.capacity.record_stage(task_id, TaskReadyStage.SUBMITTED)
        self.capacity.record_stage(task_id, TaskReadyStage.QUEUED)
        if task.idempotency_key:
            self._idempotency[task.idempotency_key] = task_id
        handle = LocalRuntimeTaskHandle(self, task_id, task.turn_id)
        self._handles[task_id] = handle
        persisted = self._persist()
        queued_state = self._states[task_id]
        self._notify_fence_acquired(queued_state)
        if self._states[task_id].fence_token:
            self._trace_runtime_event(
                task_id,
                "execution_fence_acquired",
                self._fence_trace_payload(queued_state),
            )
        self._ensure_heartbeat()
        if persisted:
            self._schedule(handle, task)
        return handle

    def submit_submission(
        self,
        submission: TaskSubmission,
        executor: RuntimeTaskExecutorPort,
    ) -> RuntimeTaskHandle:
        """Submit the explicit async API envelope while preserving one task."""
        return self.submit(submission.to_runtime_task(), executor)


    def _park_external_operation_waits(
        self,
        task_id: str,
        state: RuntimeTaskState,
        decision: TaskRecoveryDecision,
    ) -> bool:
        waits = decision.metadata.get("external_waits")
        if (
            self.wait_store is None
            or not isinstance(waits, (list, tuple))
            or not waits
        ):
            return False
        selected = next(
            (item for item in waits if isinstance(item, Mapping)), None)
        if selected is None:
            return False
        effect_id = str(selected.get("effect_id") or "")
        raw_ref = selected.get("external_ref")
        if not effect_id or not isinstance(raw_ref, Mapping):
            return False
        wait_id = "external-" + hashlib.sha256(
            json.dumps(
                {
                    "task_id": task_id,
                    "effect_id": effect_id,
                    "external_ref": dict(raw_ref),
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        ).hexdigest()[:20]
        poll_after = max(0.0, float(str(
            selected.get("poll_after") or 0.0)))
        deadline_raw = selected.get("deadline_at")
        deadline_at = (
            float(str(deadline_raw))
            if deadline_raw not in (None, "") else None
        )
        wait_store = cast(WaitRecordStorePort, self.wait_store)
        existing = wait_store.get(wait_id)
        if (
            existing is not None
            and existing.status is not WaitRecordStatus.PENDING
        ):
            existing = None
        task = self._task_specs.get(task_id)
        session_id = (
            state.checkpoint.session_id
            if state.checkpoint is not None
            else str(getattr(task, "origin_session_id", "") or "")
        )
        if existing is None:
            wait_store.create(WaitRecord(
                wait_id=wait_id,
                task_id=task_id,
                session_id=session_id,
                kind="external_operation",
                reason=(
                    "external operation is queued or running: "
                    f"{raw_ref.get('object_id') or ''}"
                ),
                resume_token=str(raw_ref.get("object_id") or effect_id),
                deadline_at=deadline_at,
                timeout_action=(
                    WaitTimeoutAction.ESCALATE
                    if deadline_at is not None
                    else WaitTimeoutAction.KEEP_WAITING
                ),
                metadata={
                    "effect_id": effect_id,
                    "external_ref": dict(raw_ref),
                    "next_poll_at": poll_after,
                    "operation_id": str(
                        selected.get("operation_id") or ""),
                },
            ))
        elif existing.status is WaitRecordStatus.PENDING:
            wait_store.update(replace(
                existing,
                metadata={
                    **dict(existing.metadata),
                    "next_poll_at": poll_after,
                    "external_ref": dict(raw_ref),
                },
            ))
        previous = state
        state = replace(
            state,
            recovery_decision=decision,
            sequence=state.sequence + 1,
            updated_at=time.time(),
        )
        self._states[task_id] = state
        self.record_waiting(
            task_id,
            WaitCondition(
                kind=WaitKind.EXTERNAL_OPERATION,
                request_id=str(raw_ref.get("object_id") or effect_id),
                reason=(
                    "durable external operation is pending"),
                resume_token=str(
                    raw_ref.get("object_id") or effect_id),
                deadline_at=deadline_at,
                metadata={
                    "wait_id": wait_id,
                    "effect_id": effect_id,
                    "external_ref": dict(raw_ref),
                    "review": previous.status.value,
                },
            ),
            allow_terminal=True,
        )
        self._persist(force=True)
        return True

    def _schedule(
        self,
        handle: LocalRuntimeTaskHandle,
        task: RuntimeTask,
    ) -> None:
        existing = self._tasks.get(handle.task_id)
        if existing is not None and not existing.done():
            return
        asyncio_task = asyncio.get_running_loop().create_task(
            self._run_task_not_before(handle.task_id, task),
            name=f"krelcode-task-{handle.task_id}",
        )
        self._tasks[handle.task_id] = asyncio_task
        handle.set_task(asyncio_task)

    async def _run_task_not_before(
        self,
        task_id: str,
        task: RuntimeTask,
    ) -> str:
        state = self.inspect(task_id)
        phase_wake_at = (
            state.phase.wake_at
            if state.phase is not None else None)
        wake_at = max(
            (
                item for item in (task.not_before, phase_wake_at)
                if item is not None
            ),
            default=None,
        )
        if wake_at is not None:
            delay = wake_at - time.time()
            if delay > 0:
                await asyncio.sleep(delay)
        return await self._run_task(task_id, task)

    def _scheduling_class(self, task: RuntimeTask) -> TaskSchedulingClass:
        raw = str(task.metadata.get("scheduling_class") or "").strip()
        if raw:
            try:
                return TaskSchedulingClass(raw)
            except ValueError:
                pass
        priority = TaskPriority(task.priority)
        if (
            priority is not TaskPriority.NORMAL
            or "task_submission" in task.metadata
        ):
            if priority in {TaskPriority.URGENT, TaskPriority.HIGH}:
                return TaskSchedulingClass.INTERACTIVE
            if priority is TaskPriority.LOW:
                return TaskSchedulingClass.BACKGROUND
            return TaskSchedulingClass.NORMAL
        if bool(task.metadata.get("interactive", False)):
            return TaskSchedulingClass.INTERACTIVE
        if task.parent_task_id:
            return TaskSchedulingClass.BACKGROUND
        return TaskSchedulingClass.NORMAL

    def _new_queued_state(self, task_id: str, task: RuntimeTask) -> RuntimeTaskState:
        now = time.time()
        environment_digest = task.sandbox.environment.digest if task.sandbox.environment is not None else ""
        deadline_at = task.deadline_at
        budget_timeout = task.budget.timeout_seconds
        if deadline_at is None and budget_timeout is not None: deadline_at = now + budget_timeout
        if deadline_at is None and self.default_timeout_seconds is not None: deadline_at = now + self.default_timeout_seconds
        workspace_id = task.workspace_id or str(
            task.metadata.get("workspace_id")
            or (
                task.environment.metadata.get("workspace_id")
                if task.environment is not None else ""
            )
            or "")
        lease = self._new_lease(task_id)
        if self.fence_store is not None:
            fence = self.fence_store.acquire(
                task_id=task_id,
                workspace_id=workspace_id,
                owner_id=self.owner,
                lease_id=lease.lease_id,
                ttl_seconds=self.lease_seconds,
            )
            lease = replace(
                lease,
                workspace_id=workspace_id,
                execution_epoch=fence.execution_epoch,
                fence_token=fence.fence_token,
                heartbeat_at=fence.heartbeat_at,
            )
        else:
            lease = replace(
                lease,
                workspace_id=workspace_id,
                heartbeat_at=now,
            )
        state = RuntimeTaskState(
            task_id=task_id, turn_id=task.turn_id,
            status=RuntimeTaskStatus.QUEUED,
            business_task_id=task.business_task_id,
            runtime_execution_id=task.runtime_execution_id,
            attribution_status=task.attribution_status,
            lease=lease,
            sequence=1,
            deadline_at=deadline_at,
            parent_task_id=task.parent_task_id, root_task_id=task.root_task_id,
            creator=task.creator,
            executor=task.executor,
            continuation=task.continuation,
            phase=task.phase,
            cancel_mode=task.cancel_mode,
            environment_digest=environment_digest,
            workspace_id=workspace_id,
            execution_epoch=lease.execution_epoch,
            fence_token=lease.fence_token,
            worker_id=self.owner,
            heartbeat_at=lease.heartbeat_at,
            environment_template_id=task.environment_template_id,
            environment_template_version=task.environment_template_version,
            environment_template_digest=task.environment_template_digest,
            dependency_lock_digest=task.dependency_lock_digest,
            base_snapshot_id=task.base_snapshot_id,
            reset_generation=task.reset_generation,
            responsibility_manifest=task.responsibility_manifest,
            execution_topology=task.execution_topology,
            capability_grant=(
                task.capability_grant
                or _capability_grant_for_task(task_id, task)
            ),
            attribution=task.attribution,
            updated_at=now,
        )
        self.register_task_state_object(state)
        return state




class TaskLifecycleMixin:
    """Task transition, finalization and completion helpers for ``LocalTaskRuntime``."""

    def _transition(
        self,
        task_id: str,
        status: RuntimeTaskStatus,
        *,
        lease: Optional[RuntimeLease] = None,
        error: str = "",
        started_at: Optional[float] = None,
        paused_at: Optional[float] = None,
        reason: str = "",
        extra: Mapping[str, object] | None = None,
    ) -> None:
        self._flush_progress_before_event(
            task_id, "task_state_transition")
        current = self._states[task_id]
        target = RuntimeTaskStatus(status)
        if target is current.status:
            return
        validate_task_status_transition(current.status, target)
        transition = TaskStatusTransition(
            task_id=task_id,
            from_status=current.status.value,
            to_status=target.value,
            reason=reason or error or "runtime transition",
            trigger_event_id=current.event_cursor.event_id,
            state_sequence=current.sequence + 1,
            execution_epoch=current.execution_epoch,
            fence_token=current.fence_token,
        )
        self._states[task_id] = replace(
            current,
            status=target,
            lease=lease,
            sequence=current.sequence + 1,
            error=error,
            started_at=current.started_at if started_at is None else started_at,
            paused_at=paused_at,
            updated_at=time.time(),
            **cast(Any, dict(extra or {})),
        )
        cursor = self._append_trace(
            task_id,
            "task_state_transition",
            transition.to_dict(),
            expected_state_sequence=current.sequence,
            resulting_state_sequence=current.sequence + 1,
        )
        if cursor is None:
            self._states[task_id] = current
            raise RuntimeStateCommitError(
                "task transition event append failed")
        if not self._persist(force=target.terminal):
            return
        self._sync_state_pointer(task_id, cursor)

    def _record_direct_transition(
        self,
        previous: RuntimeTaskState,
        updated: RuntimeTaskState,
        *,
        reason: str,
    ) -> Optional[TaskEventCursor]:
        self._flush_progress_before_event(
            updated.task_id, "task_state_transition")
        target = validate_task_status_transition(
            previous.status, updated.status)
        transition = TaskStatusTransition(
            task_id=updated.task_id,
            from_status=previous.status.value,
            to_status=target.value,
            reason=reason,
            trigger_event_id=previous.event_cursor.event_id,
            state_sequence=updated.sequence,
            execution_epoch=updated.execution_epoch,
            fence_token=updated.fence_token,
        )
        return self._append_trace(
            updated.task_id,
            "task_state_transition",
            transition.to_dict(),
            expected_state_sequence=previous.sequence,
            resulting_state_sequence=updated.sequence,
        )

    def _fail_task(self, task_id: str, error: Exception) -> None:
        self._transition(
            task_id,
            RuntimeTaskStatus.FAILED,
            lease=None,
            error=f"{type(error).__name__}: {error}",
        )
        self._set_error_info(task_id, error)
        self._set_completion_exception(task_id, error)
        self._finalize_execution(task_id)

    def _finalize_execution(self, task_id: str) -> None:
        state = self._states.get(task_id)
        if state is None or not state.status.terminal:
            return
        if task_id not in self._capacity_finalized:
            self._capacity_finalized.add(task_id)
            task = self._task_specs.get(task_id)
            self.capacity.task_terminal(
                task_id,
                task.identity.tenant_id if task is not None else "",
            )
        if self.commit_coordinator is not None and self.state_pointer_store is not None:
            previous_pointer = None
            get_pointer = getattr(self.state_pointer_store, "get", None)
            if callable(get_pointer):
                previous_pointer = get_pointer(task_id)
            delete_pointer = getattr(
                self.state_pointer_store, "delete", None)

            def compensate_pointer() -> None:
                if (
                    previous_pointer is None
                    and callable(delete_pointer)
                ):
                    delete_pointer(task_id)

            result = self.commit_coordinator.commit(
                CrossStoreCommitPlan(
                    plan_id="",
                    session_id=(
                        state.checkpoint.session_id
                        if state.checkpoint is not None else ""),
                    task_ids=(task_id,),
                    # Task facts are persisted by the terminal state
                    # transition. Completion coordination only advances the
                    # authoritative pointer; re-persisting here would run the
                    # commit path a second time after the loop is terminal.
                    atomic_components=("state_pointer",),
                    compensation_components=("state_pointer",),
                    derived_invalidation=(task_id,),
                    expected_revisions={"state_pointer": str(state.sequence)},
                    component_manifests={
                        "state_pointer": {
                            "task_id": task_id,
                            "state_sequence": state.sequence,
                            "event_cursor": state.event_cursor.sequence,
                        },
                    },
                    metadata={"commit_kind": "terminal_state_pointer"},
                ),
                atomic_operations={
                    "state_pointer": lambda: self.update_state_pointer(
                        task_id),
                },
                compensations={"state_pointer": compensate_pointer},
                invalidate=lambda object_id: (
                    self._invalidate_derived_state(task_id, object_id)),
            )
            if not result.committed:
                self._append_trace(
                    task_id,
                    "completion_commit_failed",
                    result.to_dict(),
                )
        else:
            self.update_state_pointer(task_id)
        self._revoke_fence(task_id, state)

    def _invalidate_derived_state(
        self,
        task_id: str,
        root_object_id: str,
    ) -> None:
        invalidated: tuple[str, ...] = ()
        catalog = self.state_object_catalog
        mark_stale = getattr(catalog, "mark_derived_stale", None)
        if callable(mark_stale) and root_object_id:
            invalidated = tuple(
                str(item) for item in mark_stale(root_object_id))
        self._append_trace(
            task_id,
            "derived_state_invalidated",
            {
                "root_object_id": root_object_id,
                "invalidated_object_ids": list(invalidated),
            },
        )

    def _set_error_info(
        self,
        task_id: str,
        error: BaseException | str,
    ) -> None:
        state = self.inspect(task_id)
        info = classify_task_error(error)
        self._states[task_id] = replace(
            state,
            error_info=info,
            sequence=state.sequence + 1,
            updated_at=time.time(),
        )
        self._persist(force=True)

    def _reset_completion(self, task_id: str) -> None:
        self._completions[task_id] = asyncio.get_running_loop().create_future()

    def _ensure_completion(self, task_id: str) -> None:
        if task_id not in self._completions:
            self._reset_completion(task_id)

    def _set_completion_result(self, task_id: str, result: str) -> None:
        completion = self._completions.get(task_id)
        if completion is not None and not completion.done():
            completion.set_result(result)

    def _set_completion_exception(
        self,
        task_id: str,
        error: BaseException,
    ) -> None:
        completion = self._completions.get(task_id)
        if completion is not None and not completion.done():
            completion.set_exception(error)

    def _cancel_completion(self, task_id: str) -> None:
        completion = self._completions.get(task_id)
        if completion is not None and not completion.done():
            completion.cancel()

