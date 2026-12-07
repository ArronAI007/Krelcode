"""Recovery, rebuild and bundle capture for the local task runtime."""

# mypy: disable-error-code="arg-type,attr-defined,no-any-return,has-type,override,misc,unused-ignore,var-annotated"

from __future__ import annotations

import json
import time
import uuid
from dataclasses import replace
from itertools import count
from pathlib import Path
from typing import Mapping, cast
from krelcode.contracts.runtime_state import RuntimeTaskStatus, TaskRecoveryBundle
from krelcode.contracts.runtime_state import RuntimeCheckpointRef, RuntimeTaskState
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort, RuntimeTaskHandle
from krelcode.contracts.checkpoint import CheckpointMetrics, CheckpointTrigger
from krelcode.contracts.execution_fence import ExecutionFence, ExecutionFenceAcquireMode, FenceConflictError
from krelcode.contracts.loop import WaitCondition, WaitKind
from krelcode.contracts.task_lifecycle import RuntimeStateCommit, TaskEventCursor, TaskRecoveryCheck, TaskRecoveryDecision
from krelcode.contracts.side_effects import SideEffectStatus
from krelcode.contracts.side_effects_derivation import evaluate_side_effect_replay
from krelcode.contracts.waiting import WakeEvent
from .task_state_store import RuntimeStateStoreCorrupted, load_runtime_task_records, state_from_mapping, state_to_mapping, task_from_mapping, task_to_mapping
from .wait_gate import PendingWaitGateAction, evaluate_pending_wait_gate
from .task_rebuild import TaskRebuildAction, TaskSchedulableRebuildResult, TaskSchedulingRebuildPolicy
from ...contracts.task_errors import RuntimeTaskRecoveryBlocked
from .task_handle import LocalRuntimeTaskHandle
from .recovery_control import commit_recovery_continuation, prepare_and_verify_recovery
from .task_runtime_support import _wait_resume_budget_check as _wait_resume_budget_check


from .task_runtime_rebuild import TaskRebuildMixin


class TaskRecoveryMixin(TaskRebuildMixin):
        async def recover(
            self,
            task_id: str,
            executor: RuntimeTaskExecutorPort,
            *,
            fence: ExecutionFence | None = None,
            resume_pending_wait: bool = False,
            wake_event: WakeEvent | None = None,
        ) -> RuntimeTaskHandle:
            """Resume an interrupted task from its last checkpoint reference."""
            if self._closed:
                raise RuntimeError("LocalTaskRuntime 已关闭")
            task = self._task_specs.get(task_id)
            if task is None:
                raise KeyError(f"未知 runtime task: {task_id}")
            state = self.inspect(task_id)
            if state.status not in {
                RuntimeTaskStatus.INTERRUPTED,
                RuntimeTaskStatus.PAUSED,
                RuntimeTaskStatus.WAITING,
                RuntimeTaskStatus.WAITING_STORAGE,
            }:
                raise RuntimeError(
                    "只有 interrupted/paused/waiting/waiting_storage "
                    "task 可恢复，"
                    f"当前为 {state.status.value}")
            wait_gate = evaluate_pending_wait_gate(
                state=state,
                wait_store=self.wait_store,
                approval_case_store=self.approval_case_store,
                wake_event=wake_event,
                allow_resume=resume_pending_wait,
            )
            if wait_gate.action is PendingWaitGateAction.BLOCK:
                raise RuntimeTaskRecoveryBlocked(TaskRecoveryDecision(
                    allowed=False,
                    requires_user=True,
                    checks=wait_gate.checks,
                    continuation=state.continuation or task.continuation,
                    metadata={
                        "failure_class": "pending_wait",
                        "reason": wait_gate.reason,
                    },
                ))
            budget_check = _wait_resume_budget_check(task, state)
            if not budget_check.passed:
                raise RuntimeTaskRecoveryBlocked(TaskRecoveryDecision(
                    allowed=False,
                    requires_user=True,
                    checks=(budget_check,),
                    continuation=state.continuation or task.continuation,
                    metadata={"failure_class": "budget_exhausted"},
                ))
            state = (
                self._adopt_recovery_fence(task, state, fence)
                if fence is not None
                else self._acquire_recovery_fence(task_id, task, state)
            )
            self._states[task_id] = state
            if not self._persist(force=True):
                self._mark_waiting_storage(task_id, self.last_persist_error)
                raise RuntimeTaskRecoveryBlocked(TaskRecoveryDecision(
                    allowed=False,
                    checks=(TaskRecoveryCheck(
                        code="storage.fence_commit",
                        passed=False,
                        reason=self.last_persist_error,
                    ),),
                    continuation=state.continuation or task.continuation,
                    metadata={"failure_class": "storage_unavailable"},
                ))
            self._trace_runtime_event(
                task_id,
                "recovery_fence_acquired",
                self._fence_trace_payload(state),
            )
            self._notify_fence_acquired(state)
            if wait_gate.action is PendingWaitGateAction.REJECT:
                self._executors[task_id] = executor
                self._transition(
                    task_id,
                    RuntimeTaskStatus.FAILED,
                    lease=None,
                    reason=wait_gate.reason,
                    error=wait_gate.reason,
                )
                self._set_error_info(task_id, wait_gate.reason)
                error = RuntimeError(wait_gate.reason)
                self._set_completion_exception(task_id, error)
                handle = self._handles.get(task_id)
                if handle is None:
                    handle = LocalRuntimeTaskHandle(
                        self, task_id, task.turn_id)
                    self._handles[task_id] = handle
                return handle
            if wait_gate.action is PendingWaitGateAction.HOLD:
                wait = wait_gate.selected_wait or wait_gate.waits[0]
                self._executors[task_id] = executor
                state = self.record_waiting(
                    task_id,
                    WaitCondition(
                        kind=wait.kind or WaitKind.EXTERNAL_EVENT.value,
                        request_id=wait.resume_token or wait.wait_id,
                        reason=wait.reason or wait_gate.reason,
                        resume_token=wait.resume_token or wait.wait_id,
                        deadline_at=wait.deadline_at,
                    ),
                    allow_terminal=True,
                )
                self._trace_runtime_event(
                    task_id,
                    "recovery_waiting",
                    {
                        "wait_id": wait.wait_id,
                        "wait_kind": wait.kind,
                        "reason": wait_gate.reason,
                    },
                )
                handle = self._handles.get(task_id)
                if handle is None:
                    handle = LocalRuntimeTaskHandle(
                        self, task_id, task.turn_id)
                    self._handles[task_id] = handle
                return handle
            decision = await prepare_and_verify_recovery(
                self,
                task_id, task, state, executor)
            # Authoritative side-effect reconciliation commits new state while
            # preflight runs. Never overwrite those facts with the preflight input.
            state = self.inspect(task_id)
            if not decision.allowed and self._park_external_operation_waits(
                task_id, state, decision
            ):
                handle = self._handles.get(task_id)
                if handle is None:
                    handle = LocalRuntimeTaskHandle(
                        self, task_id, task.turn_id)
                    self._handles[task_id] = handle
                return handle
            if not decision.allowed:
                state = commit_recovery_continuation(
                    self,
                    task_id, state, decision.continuation)
                self._states[task_id] = replace(
                    state,
                    recovery_decision=decision,
                    sequence=state.sequence + 1,
                    updated_at=time.time(),
                )
                self._persist(force=True)
                raise RuntimeTaskRecoveryBlocked(decision)
            state = commit_recovery_continuation(
                self,
                task_id, state, decision.continuation)
            self._executors[task_id] = executor
            self._reset_completion(task_id)
            previous_state = state
            recovered_state = replace(
                state,
                status=RuntimeTaskStatus.QUEUED,
                lease=state.lease,
                sequence=state.sequence + 1,
                error="",
                paused_at=None,
                updated_at=time.time(),
                resume_from_checkpoint_id=(
                    state.checkpoint.checkpoint_id if state.checkpoint else ""),
                continuation=decision.continuation or state.continuation,
                recovery_decision=decision,
            )
            self._record_direct_transition(
                previous_state,
                recovered_state,
                reason="recovery preflight passed",
            )
            self._states[task_id] = recovered_state
            handle = self._handles.get(task_id)
            if handle is None:
                handle = LocalRuntimeTaskHandle(self, task_id, task.turn_id)
                self._handles[task_id] = handle
            if not self._persist(force=True):
                self._mark_waiting_storage(task_id, self.last_persist_error)
                raise RuntimeTaskRecoveryBlocked(TaskRecoveryDecision(
                    allowed=False,
                    checks=(TaskRecoveryCheck(
                        code="storage.recovery_commit",
                        passed=False,
                        reason=self.last_persist_error,
                    ),),
                    continuation=state.continuation,
                    metadata={"failure_class": "storage_unavailable"},
                ))
            self._trace_runtime_event(
                task_id,
                "recovery_resumed",
                self._fence_trace_payload(self._states[task_id]),
            )
            self._ensure_heartbeat()
            self._schedule(handle, task)
            return handle






        async def recover_from_bundle(
            self,
            bundle_id: str,
            executor: RuntimeTaskExecutorPort,
            *,
            fence: ExecutionFence | None = None,
        ) -> RuntimeTaskHandle:
            """Rebuild missing task state from a bundle, then run normal recovery."""
            started = time.perf_counter()
            store = self.recovery_bundle_store
            load = getattr(store, "load", None)
            if not callable(load):
                raise RuntimeError("Recovery Bundle Store 不可用")
            bundle = cast(TaskRecoveryBundle | None, load(bundle_id))
            if bundle is None:
                raise KeyError(f"未知 Recovery Bundle: {bundle_id}")
            if bundle.task_id in self._task_specs:
                raise RuntimeError(
                    f"Task State 已存在，不应覆盖: {bundle.task_id}")
            if not bundle.task_spec_payload:
                raise RuntimeError("Recovery Bundle 缺少 Task Spec")
            task = task_from_mapping(bundle.task_spec_payload)
            if task.task_id != bundle.task_id:
                raise RuntimeError("Recovery Bundle Task Spec ID 不匹配")
            state = state_from_mapping(bundle.state_payload)
            if state.task_id != bundle.task_id:
                raise RuntimeError("Recovery Bundle State ID 不匹配")
            state = self._reconcile_loaded_event_state(bundle.task_id, state)
            if state.status is RuntimeTaskStatus.WAITING_STORAGE:
                raise RuntimeError(
                    f"Recovery Bundle 后续事件不一致: {state.error}")
            if state.status.terminal and (
                state.status is not RuntimeTaskStatus.INTERRUPTED
            ):
                raise RuntimeError(
                    "Recovery Bundle 对应任务已终态: "
                    f"{state.status.value}")
            if state.status is not RuntimeTaskStatus.INTERRUPTED:
                previous = state
                state = replace(
                    state,
                    status=RuntimeTaskStatus.INTERRUPTED,
                    lease=None,
                    sequence=state.sequence + 1,
                    error="recovered from immutable recovery bundle",
                    updated_at=time.time(),
                )
            else:
                previous = None
            if fence is not None:
                self._validate_recovery_fence(task, state, fence)
                state = replace(
                    state,
                    lease=None,
                    fence_token="",
                    worker_id="",
                    heartbeat_at=0.0,
                    sequence=state.sequence + 1,
                    updated_at=time.time(),
                )
            self._task_specs[task.task_id] = task
            self._states[task.task_id] = state
            if task.idempotency_key:
                self._idempotency[task.idempotency_key] = task.task_id
            self._handles[task.task_id] = LocalRuntimeTaskHandle(
                self, task.task_id, state.turn_id)
            if previous is not None:
                self._record_direct_transition(
                    previous,
                    state,
                    reason="recovered from immutable recovery bundle",
                )
            self._restore_bundle_children(bundle)
            self._restore_bundle_waits(bundle)
            if not self._persist(force=True):
                if self.last_persist_error.startswith("state_store_corrupt:"):
                    self._backup_corrupt_state_store(task.task_id)
                    self._persisted_sequences = {}
                    if not self._persist(force=True):
                        raise RuntimeError(self.last_persist_error)
                else:
                    raise RuntimeError(self.last_persist_error)
            self.update_state_pointer(task.task_id)
            recovered_handle = await self.recover(
                task.task_id, executor, fence=fence)
            restore_ms = (time.perf_counter() - started) * 1000.0
            record_restore = getattr(
                self.checkpoint_metrics_store, "record_restore", None)
            if callable(record_restore):
                record_restore(bundle.bundle_id, restore_ms)
            return recovered_handle


        def pending_reconcile_tasks(self) -> tuple[str, ...]:
            """收尾超预算、停在 ``CANCELLING`` 等待对账的任务。

            ``cancel()`` 超预算时写 ``pending_reconcile``（见
            ``task_cancel_budget.mark_pending_cancel``）；这里是让它"看得见"
            的唯一入口，启动期与 doctor 都消费它。
            """
            pending: list[str] = []
            for candidate_id, candidate in self._states.items():
                if candidate.status is not RuntimeTaskStatus.CANCELLING:
                    continue
                details = getattr(candidate.error_info, "details", None) or {}
                if isinstance(details, Mapping) and details.get(
                        "pending_reconcile"):
                    pending.append(candidate_id)
            return tuple(sorted(pending))

        def reconcile_pending_cancels(self) -> tuple[str, ...]:
            """把待对账的取消收口为 ``CANCELLED``，返回被收口的 task id。

            只收口"物理任务确实已经结束"的记录；仍在跑的保持 pending——否则
            就是把"以为停了其实还在跑"写进持久状态。
            """
            closed: list[str] = []
            for pending_id in self.pending_reconcile_tasks():
                physical = self._tasks.get(pending_id)
                if physical is not None and not physical.done():
                    continue
                # 走正规状态迁移：它负责 journal 事件、序号与指针一致性；
                # 直接 replace 会让重载时的完整性校验把记录隔离成
                # WAITING_STORAGE（"修好了却读不出来"）。
                self._transition(
                    pending_id,
                    RuntimeTaskStatus.CANCELLED,
                    lease=None,
                    reason="pending cancel reconciled",
                )
                current = self._states[pending_id]
                self._states[pending_id] = replace(
                    current, error_info=None, error="")
                self._persist(force=True)
                self._tasks.pop(pending_id, None)
                closed.append(pending_id)
            return tuple(closed)


        def _acquire_recovery_fence(
            self,
            task_id: str,
            task: RuntimeTask,
            state: RuntimeTaskState,
        ) -> RuntimeTaskState:
            workspace_id = state.workspace_id or task.workspace_id or str(
                task.metadata.get("workspace_id")
                or (
                    task.environment.metadata.get("workspace_id")
                    if task.environment is not None else ""
                )
                or "")
            lease = self._new_lease(task_id)
            if self.fence_store is None:
                execution_epoch = state.execution_epoch + 1
                fence_token = f"local-{uuid.uuid4().hex}"
                lease = replace(
                    lease,
                    workspace_id=workspace_id,
                    execution_epoch=execution_epoch,
                    fence_token=fence_token,
                    heartbeat_at=time.time(),
                )
                return replace(
                    state,
                    workspace_id=workspace_id,
                    execution_epoch=execution_epoch,
                    fence_token=fence_token,
                    worker_id=self.owner,
                    heartbeat_at=lease.heartbeat_at,
                    lease=lease,
                    sequence=state.sequence + 1,
                    updated_at=time.time(),
                )
            fence = self.fence_store.acquire(
                task_id=task_id,
                workspace_id=workspace_id,
                owner_id=self.owner,
                lease_id=lease.lease_id,
                ttl_seconds=self.lease_seconds,
                mode=ExecutionFenceAcquireMode.HANDOFF,
                expected_execution_epoch=state.execution_epoch,
                expected_owner_id=state.worker_id,
                reason="runtime recovery handoff",
            )
            lease = replace(
                lease,
                workspace_id=workspace_id,
                execution_epoch=fence.execution_epoch,
                fence_token=fence.fence_token,
                heartbeat_at=fence.heartbeat_at,
            )
            return replace(
                state,
                workspace_id=workspace_id,
                execution_epoch=fence.execution_epoch,
                fence_token=fence.fence_token,
                worker_id=self.owner,
                heartbeat_at=fence.heartbeat_at,
                lease=lease,
                sequence=state.sequence + 1,
                updated_at=time.time(),
            )




