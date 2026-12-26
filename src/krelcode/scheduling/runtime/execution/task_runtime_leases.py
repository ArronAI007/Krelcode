"""Lease, fencing, and heartbeat mechanics for LocalTaskRuntime."""

# mypy: disable-error-code="arg-type,attr-defined,assignment,has-type,no-any-return"

from __future__ import annotations

import asyncio
import os
import tempfile
import time
import uuid
from dataclasses import replace
from typing import Callable, Optional

from krelcode.contracts.architecture import ExecutionLocation
from krelcode.contracts.execution_fence import (
    ExecutionFence,
    FenceConflictError,
)
from krelcode.contracts.runtime_state import (
    RuntimeLease,
    RuntimeTaskState,
    RuntimeTaskStatus,
    TaskEventCursor,
)
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.task_lifecycle import TaskErrorClass, TaskErrorInfo
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.side_effects import SideEffectStatus
from krelcode.contracts.task_errors import (
    RuntimeTaskConflict,
    RuntimeTaskRecoveryBlocked,
    RuntimeTaskTimeout,
)
from krelcode.contracts.task_lifecycle_derivation import classify_task_error
from krelcode.contracts.waiting import WakeEvent
from .recovery_control import (
    commit_recovery_continuation,
    prepare_and_verify_recovery,
)
from .task_cancel_budget import mark_pending_cancel, reap_with_budget
from .task_handle import LocalRuntimeTaskHandle
from krelcode.contracts.workspace_control import (
    WorkspaceFencingEvent,
    WorkspaceFencingEventType,
)


class TaskLeaseMixin:
    """Lease and execution-fence state for ``LocalTaskRuntime``."""

    _heartbeat_task: asyncio.Task[None] | None
    fence_acquired_callback: Callable[[RuntimeTaskState], None] | None
    fence_heartbeat_callback: Callable[[RuntimeTaskState], None] | None

    def _notify_fence_acquired(self, state: RuntimeTaskState) -> None:
        callback = self.fence_acquired_callback
        if not callable(callback):
            return
        try:
            callback(state)
        except Exception as exc:
            updated = replace(
                state,
                status=RuntimeTaskStatus.INTERRUPTED,
                lease=None,
                error=(
                    "workspace fence binding failed: "
                    f"{type(exc).__name__}: {exc}"),
                sequence=state.sequence + 1,
                updated_at=time.time(),
            )
            self._states[state.task_id] = updated
            self._persist(force=True)
            raise RuntimeTaskConflict(updated.error) from exc

    def _new_lease(self, task_id: str) -> RuntimeLease:
        now = time.time()
        return RuntimeLease(
            lease_id=f"lease-{uuid.uuid4().hex[:12]}",
            task_id=task_id,
            owner=self.owner,
            acquired_at=now,
            expires_at=now + self.lease_seconds,
        )

    def _lease_for_state(
        self,
        task_id: str,
        state: RuntimeTaskState,
    ) -> RuntimeLease:
        return replace(
            self._new_lease(task_id),
            workspace_id=state.workspace_id,
            execution_epoch=state.execution_epoch,
            fence_token=state.fence_token,
            heartbeat_at=state.heartbeat_at or time.time(),
        )

    def _remaining_timeout(self, state: RuntimeTaskState) -> Optional[float]:
        if state.deadline_at is None:
            return None
        remaining = state.deadline_at - time.time()
        if remaining <= 0:
            raise RuntimeTaskTimeout("task deadline exceeded")
        return remaining

    def _adopt_recovery_fence(
        self,
        task: RuntimeTask,
        state: RuntimeTaskState,
        fence: ExecutionFence,
    ) -> RuntimeTaskState:
        self._validate_recovery_fence(task, state, fence)
        workspace_id = (
            fence.workspace_id
            or state.workspace_id
            or task.workspace_id
        )
        if (
            state.workspace_id
            and fence.workspace_id
            and state.workspace_id != fence.workspace_id
        ):
            raise RuntimeTaskConflict(
                "ExecutionFence workspace 与任务状态不一致")
        lease = replace(
            self._new_lease(state.task_id),
            lease_id=fence.lease_id,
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
            worker_id=fence.owner_id,
            heartbeat_at=fence.heartbeat_at,
            lease=lease,
            sequence=state.sequence + 1,
            updated_at=time.time(),
        )

    def _validate_recovery_fence(
        self,
        task: RuntimeTask,
        state: RuntimeTaskState,
        fence: ExecutionFence,
    ) -> None:
        if not fence.active:
            raise FenceConflictError(
                f"Recovery fence 已失效: {fence.task_id}")
        if fence.task_id != task.task_id:
            raise FenceConflictError(
                "Recovery fence task 不匹配: "
                f"{fence.task_id} != {task.task_id}")
        if (
            state.workspace_id
            and fence.workspace_id
            and state.workspace_id != fence.workspace_id
        ):
            raise FenceConflictError(
                "Recovery fence workspace 不匹配")
        if fence.execution_epoch <= state.execution_epoch:
            raise FenceConflictError(
                "Recovery fence 未产生新的 execution epoch: "
                f"{fence.execution_epoch} <= {state.execution_epoch}")
        if self.fence_store is not None and not self.fence_store.validate(
            task.task_id,
            fence_token=fence.fence_token,
            execution_epoch=fence.execution_epoch,
            workspace_id=fence.workspace_id,
        ):
            raise FenceConflictError(
                "Recovery fence 未通过 store 校验")

    def validate_execution_fence(
        self,
        task_id: str,
        *,
        execution_epoch: int,
        fence_token: str,
        workspace_id: str = "",
    ) -> bool:
        if self.fence_store is None:
            return True
        if not fence_token:
            return False
        allowed = self.fence_store.validate(
            task_id,
            fence_token=fence_token,
            execution_epoch=execution_epoch,
            workspace_id=workspace_id,
        )
        if allowed:
            self._trace_runtime_event(
                task_id,
                "execution_fence_validated",
                {
                    "execution_epoch": execution_epoch,
                    "fence_token": fence_token,
                },
            )
        else:
            self._record_workspace_fence_metric(
                WorkspaceFencingEventType.FENCE_REJECTED,
                task_id,
                workspace_id=workspace_id,
                execution_epoch=execution_epoch,
                fence_token=fence_token,
            )
        return allowed

    def _record_workspace_fence_metric(
        self,
        event_type: WorkspaceFencingEventType,
        task_id: str,
        *,
        workspace_id: str = "",
        execution_epoch: int = 0,
        fence_token: str = "",
    ) -> None:
        store = getattr(self, "workspace_metrics_store", None)
        recorder = getattr(store, "record", None)
        if not callable(recorder):
            return
        try:
            recorder(WorkspaceFencingEvent(
                event_type=event_type,
                task_id=task_id,
                workspace_id=workspace_id,
                execution_epoch=execution_epoch,
                fence_token=fence_token,
            ))
        except Exception:
            pass

    async def heartbeat(self, task_id: str) -> RuntimeTaskState:
        state = self.inspect(task_id)
        if state.status.terminal:
            return state
        renewed = self._renew_task_lease(state)
        if renewed is not None:
            self._states[task_id] = renewed
            self._persist()
            self._trace_runtime_event(
                task_id,
                "lease_heartbeat",
                self._fence_trace_payload(renewed),
            )
        return self.inspect(task_id)

    def _ensure_heartbeat(self) -> None:
        if self._closed:
            return
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            return
        self._heartbeat_task = asyncio.get_running_loop().create_task(
            self._heartbeat_loop(),
            name=f"krelcode-runtime-heartbeat-{self.owner}",
        )

    async def _heartbeat_loop(self) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(self.heartbeat_interval_seconds)
                states = [
                    state for state in self._states.values()
                    if not state.status.terminal
                    and state.status is not RuntimeTaskStatus.PAUSED
                    and state.lease is not None
                ]
                if not states:
                    return
                changed: list[RuntimeTaskState] = []
                for state in states:
                    renewed = self._renew_task_lease(state)
                    if renewed is None:
                        continue
                    self._states[state.task_id] = renewed
                    changed.append(renewed)
                if not changed:
                    continue
                cursors: list[tuple[str, TaskEventCursor]] = []
                for state in changed:
                    cursor = self._append_trace(
                        state.task_id,
                        "lease_renewed",
                        self._fence_trace_payload(state),
                    )
                    if cursor is not None:
                        cursors.append((state.task_id, cursor))
                if self._persist():
                    for task_id, cursor in cursors:
                        self._sync_state_pointer(task_id, cursor)
        finally:
            if self._heartbeat_task is asyncio.current_task():
                self._heartbeat_task = None

    def _renew_task_lease(
        self,
        state: RuntimeTaskState,
    ) -> Optional[RuntimeTaskState]:
        lease = state.lease
        if lease is None:
            return None
        now = time.time()
        heartbeat_at = now
        expires_at = now + self.lease_seconds
        if self.fence_store is not None and state.fence_token:
            try:
                fence = self.fence_store.heartbeat(
                    state.task_id,
                    fence_token=state.fence_token,
                    ttl_seconds=self.lease_seconds,
                )
            except Exception as exc:
                self._mark_fence_lost(state.task_id, str(exc))
                return None
            heartbeat_at = fence.heartbeat_at
            expires_at = fence.expires_at
        renewed_lease = replace(
            lease,
            heartbeat_at=heartbeat_at,
            expires_at=expires_at,
        )
        renewed = replace(
            state,
            lease=renewed_lease,
            heartbeat_at=heartbeat_at,
            worker_id=self.owner,
            sequence=state.sequence + 1,
            updated_at=now,
        )
        callback = self.fence_heartbeat_callback
        if callable(callback):
            try:
                callback(renewed)
            except Exception as exc:
                self._mark_fence_lost(state.task_id, str(exc))
                return None
        return renewed

    def _mark_fence_lost(self, task_id: str, reason: str) -> None:
        state = self._states.get(task_id)
        if state is None or state.status.terminal:
            return
        info = TaskErrorInfo(
            category=TaskErrorClass.CONFLICT,
            retryable=False,
            message=f"execution fence lost: {reason}",
            details={
                "workspace_id": state.workspace_id,
                "execution_epoch": state.execution_epoch,
                "fence_token": state.fence_token,
            },
        )
        updated = replace(
            state,
            status=RuntimeTaskStatus.INTERRUPTED,
            error=info.message,
            error_info=info,
            lease=None,
            sequence=state.sequence + 1,
            updated_at=time.time(),
        )
        self._states[task_id] = updated
        transition = self._record_direct_transition(
            state, updated, reason=reason)
        self._append_trace(
            task_id,
            "execution_fence_lost",
            {
                "reason": reason,
                "execution_epoch": state.execution_epoch,
                "fence_token": state.fence_token,
                "transition_event_id": (
                    transition.event_id if transition is not None else ""),
            },
        )
        running = self._tasks.get(task_id)
        current_task = asyncio.current_task()
        if running is not None and running is not current_task and not running.done():
            running.cancel()
        completion = self._completions.get(task_id)
        if completion is not None and not completion.done():
            completion.set_exception(RuntimeTaskConflict(info.message))

    def _validate_state_commit(
        self,
        task_id: str,
        execution_epoch: int,
        fence_token: str,
    ) -> tuple[bool, str]:
        if self.fence_store is None:
            return True, ""
        if not fence_token:
            state = self._states.get(task_id)
            if state is not None and state.status in {
                RuntimeTaskStatus.INTERRUPTED,
                RuntimeTaskStatus.WAITING_STORAGE,
            }:
                return True, "legacy state without execution fence"
            return False, "missing fence token"
        allowed = self.fence_store.validate(
            task_id,
            fence_token=fence_token,
            execution_epoch=execution_epoch,
            workspace_id=(
                self._states[task_id].workspace_id
                if task_id in self._states else ""),
        )
        return (
            allowed,
            "" if allowed else "current execution epoch changed",
        )

    def _storage_available(self) -> bool:
        if self.state_path is None:
            return True
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                prefix=".krelcode-storage-probe-",
                dir=self.state_path.parent,
            ) as handle:
                handle.write(b"ok")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            self.last_persist_error = (
                f"storage probe failed: {type(exc).__name__}: {exc}")
            return False
        return True

    def _fence_trace_payload(
        self,
        state: RuntimeTaskState,
    ) -> dict[str, object]:
        return {
            "task_id": state.task_id,
            "workspace_id": state.workspace_id,
            "execution_epoch": state.execution_epoch,
            "fence_token": state.fence_token,
            "lease_id": state.lease.lease_id if state.lease else "",
            "worker_id": state.worker_id,
            "heartbeat_at": state.heartbeat_at,
            "lease_expires_at": (
                state.lease.expires_at if state.lease else 0.0),
            "environment_template_id": state.environment_template_id,
            "environment_template_version": (
                state.environment_template_version),
            "environment_template_digest": (
                state.environment_template_digest),
            "dependency_lock_digest": state.dependency_lock_digest,
            "base_snapshot_id": state.base_snapshot_id,
            "reset_generation": state.reset_generation,
            "responsibility_manifest_digest": (
                state.responsibility_manifest.digest
                if state.responsibility_manifest is not None else ""),
            "execution_topology_digest": (
                state.execution_topology.digest
                if state.execution_topology is not None else ""),
            "capability_grant_digest": (
                state.capability_grant.digest
                if state.capability_grant is not None else ""),
            "harness_location": (
                ExecutionLocation(
                    state.execution_topology.harness_location).value
                if state.execution_topology is not None else ""),
            "runtime_location": (
                ExecutionLocation(
                    state.execution_topology.runtime_location).value
                if state.execution_topology is not None else ""),
            "sandbox_location": (
                ExecutionLocation(
                    state.execution_topology.sandbox_location).value
                if state.execution_topology is not None else ""),
        }

    def _revoke_fence(
        self,
        task_id: str,
        state: RuntimeTaskState,
    ) -> None:
        if self.fence_store is None or not state.fence_token:
            return
        try:
            self.fence_store.revoke(
                task_id,
                fence_token=state.fence_token,
            )
            cursor = self._append_trace(
                task_id,
                "execution_fence_revoked",
                self._fence_trace_payload(state),
            )
            if cursor is not None and self._persist(force=True):
                self._sync_state_pointer(task_id, cursor)
        except Exception:
            return



    async def resume_waiting_task(
        self,
        task_id: str,
        wake_event: WakeEvent,
        executor: RuntimeTaskExecutorPort | None = None,
    ) -> bool:
        """Resume one durable wait only after a verified matching wake."""
        selected = executor or self._executors.get(task_id)
        if selected is None:
            return False
        try:
            await self.recover(
                task_id,
                selected,
                resume_pending_wait=True,
                wake_event=wake_event,
            )
        except (KeyError, RuntimeError, RuntimeTaskRecoveryBlocked):
            return False
        return True

    async def pause(self, task_id: str) -> bool:
        state = self.inspect(task_id)
        if state.status in {
            RuntimeTaskStatus.PAUSED,
            RuntimeTaskStatus.CANCELLING,
        } or state.status.terminal:
            return False
        self._transition(
            task_id,
            RuntimeTaskStatus.PAUSED,
            lease=None,
            paused_at=time.time(),
        )
        self._revoke_fence(task_id, self.inspect(task_id))
        task = self._tasks.get(task_id)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return True

    async def resume(self, task_id: str) -> bool:
        state = self.inspect(task_id)
        if state.status not in {
            RuntimeTaskStatus.PAUSED,
            RuntimeTaskStatus.WAITING_STORAGE,
        }:
            return False
        if state.status is RuntimeTaskStatus.WAITING_STORAGE:
            task_spec = self._task_specs.get(task_id)
            executor = self._executors.get(task_id)
            if (
                task_spec is None or executor is None
                or not self._storage_available()
            ):
                return False
        else:
            task_spec = self._task_specs.get(task_id)
            executor = self._executors.get(task_id)
            if task_spec is None or executor is None:
                return False
        state = self._acquire_recovery_fence(task_id, task_spec, state)
        self._states[task_id] = state
        if not self._persist(force=True):
            self._mark_waiting_storage(task_id, self.last_persist_error)
            return False
        self._trace_runtime_event(
            task_id,
            "recovery_fence_acquired",
            self._fence_trace_payload(state),
        )
        self._notify_fence_acquired(state)
        decision = await prepare_and_verify_recovery(
            self,
            task_id, task_spec, state, executor)
        state = self.inspect(task_id)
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
            return False
        state = commit_recovery_continuation(
            self,
            task_id, state, decision.continuation)
        handle = self._handles.get(task_id)
        if handle is None:
            handle = LocalRuntimeTaskHandle(self, task_id, task_spec.turn_id)
            self._handles[task_id] = handle
        self._ensure_completion(task_id)
        previous_state = state
        resumed_state = replace(
            state,
            status=RuntimeTaskStatus.QUEUED,
            lease=state.lease,
            sequence=state.sequence + 1,
            paused_at=None,
            updated_at=time.time(),
            resume_from_checkpoint_id=(
                state.checkpoint.checkpoint_id if state.checkpoint else ""),
            continuation=decision.continuation or state.continuation,
            recovery_decision=decision,
        )
        self._record_direct_transition(
            previous_state,
            resumed_state,
            reason="resume preflight passed",
        )
        self._states[task_id] = resumed_state
        if not self._persist(force=True):
            self._mark_waiting_storage(task_id, self.last_persist_error)
            return False
        self._trace_runtime_event(
            task_id,
            "recovery_resumed",
            self._fence_trace_payload(self._states[task_id]),
        )
        self._ensure_heartbeat()
        self._schedule(handle, task_spec)
        return True

    async def cancel(self, task_id: str) -> bool:
        state = self.inspect(task_id)
        if state.status.terminal:
            return False
        self._states[task_id] = replace(
            state,
            cancel_requested=True,
            sequence=state.sequence + 1,
            updated_at=time.time(),
        )
        children = [
            child.task_id for child in self._states.values()
            if child.parent_task_id == task_id
            and not child.status.terminal
        ]
        for child_id in children:
            await self.cancel(child_id)
        self._transition(task_id, RuntimeTaskStatus.CANCELLING)
        if not await reap_with_budget(
                self._tasks.get(task_id),
                float(getattr(self, "cancel_finish_budget_seconds", 10.0) or 0.0)):
            # 收尾超预算：停在 CANCELLING 并留下待对账证据，绝不假装已取消。
            self._states[task_id] = mark_pending_cancel(self.inspect(task_id))
            self._persist(force=True)
            return True
        self._transition(
            task_id,
            RuntimeTaskStatus.CANCELLED,
            lease=None,
        )
        cancelled = self._states[task_id]
        self._states[task_id] = replace(
            cancelled,
            error_info=TaskErrorInfo(
                category=TaskErrorClass.CANCELLED,
                message="task cancelled",
                details={
                    "propagated_children": children,
                    "side_effect_ids": [
                        item.effect_id for item in cancelled.side_effects
                    ],
                    "compensation_required": any(
                        SideEffectStatus(item.status)
                        is SideEffectStatus.COMMITTED
                        for item in cancelled.side_effects
                    ),
                },
            ),
            sequence=cancelled.sequence + 1,
            updated_at=time.time(),
        )
        self._persist(force=True)
        self._cancel_completion(task_id)
        self._finalize_execution(task_id)
        return True

    async def preserve_for_restart(self) -> tuple[str, ...]:
        """Interrupt active tasks without treating process shutdown as user cancel."""
        interrupted: list[str] = []
        self._preserve_on_cancel = True
        try:
            for task_id, task in list(self._tasks.items()):
                if task.done():
                    continue
                interrupted.append(task_id)
                task.cancel()
            if interrupted:
                await asyncio.gather(
                    *[
                        task for task in self._tasks.values()
                        if not task.done()
                    ],
                    return_exceptions=True,
                )
        finally:
            self._preserve_on_cancel = False
            self._persist(force=True)
            for task_id in interrupted:
                state = self._states.get(task_id)
                if state is not None:
                    self._revoke_fence(task_id, state)
        return tuple(sorted(interrupted))

    def _mark_waiting_storage(self, task_id: str, error: str) -> None:
        state = self._states.get(task_id)
        if state is None or state.status.terminal:
            return
        info = classify_task_error(
            error or "runtime storage unavailable")
        updated = replace(
            state,
            status=RuntimeTaskStatus.WAITING_STORAGE,
            error=info.message,
            error_info=info,
            sequence=state.sequence + 1,
            updated_at=time.time(),
        )
        self._states[task_id] = updated
        transition = (
            self._record_direct_transition(
                state, updated, reason=info.message)
            if updated.status is not state.status else None
        )
        self._append_trace(
            task_id,
            "waiting_storage",
            {
                "error": info.message,
                "retryable": info.retryable,
                "execution_epoch": state.execution_epoch,
                "fence_token": state.fence_token,
                "transition_event_id": (
                    transition.event_id if transition is not None else ""),
            },
        )


__all__ = ["TaskLeaseMixin"]
