"""In-process production runtime for submitted Agent tasks.

The runtime owns physical execution concerns only: identity, task lifecycle,
leases, bounded concurrency, deadlines, retries, pause/resume, cancellation,
checkpoint references and optional durable state.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
import time
import uuid
from dataclasses import replace
from itertools import count
from pathlib import Path
from typing import Any, Mapping, Optional, cast

from krelcode.contracts.runtime import (
    RuntimeCheckpointRef,
    RuntimeRecoveryProbePort,
    RuntimeLease,
    RuntimeTask,
    RuntimeTaskExecutorPort,
    RuntimeTaskHandle,
    RuntimeTaskRuntimePort,
    RuntimeTaskState,
    RuntimeTaskStatus,
)
from krelcode.contracts.capacity import (
    CapacityDecision,
    CapacityReasonCode,
    CapacityResourceSnapshot,
    CapacitySnapshot,
    TaskReadyStage,
    TaskReadyTimeline,
)
from krelcode.contracts.architecture import (
    ExecutionLocation,
    ResourceKind,
    ResourceRef,
)
from krelcode.contracts.isolation import TaskCapabilityGrant
from krelcode.contracts.state_objects import (
    CrossStoreCommitPlan,
    StateConsistencyClass,
    StateObjectKind,
    StateObjectManifest,
    StateObjectStatus,
    StatePointer,
    StateScope,
)
from krelcode.runtime.state_consistency import LocalCrossStoreCommitCoordinator
from krelcode.contracts.execution_fence import ExecutionFencePort
from krelcode.contracts.external_state import AuthoritativeObjectQueryPort
from krelcode.contracts.environment_models import MountMode, NetworkMode
from krelcode.core.redact import SecretRedactor
from krelcode.contracts.task_lifecycle import (
    SideEffectStatus,
    TaskErrorClass,
    TaskErrorInfo,
    TaskRecoveryCheck,
    TaskRecoveryDecision,
    TaskRecoveryVerifierPort,
    TaskResultLocation,
    classify_task_error,
)
from .task_state_store import (
    RUNTIME_TASK_STATE_VERSION,
    commit_runtime_task_payload,
    load_runtime_task_records,
    state_to_mapping,
)
from .task_events import LocalTaskEventJournal
from .task_errors import (
    RuntimeCapacityExceeded,
    RuntimeSideEffectRecoveryRequired,
    RuntimeTaskConflict,
    RuntimeTaskRecoveryBlocked,
    RuntimeTaskTimeout,
)
from .task_handle import LocalRuntimeTaskHandle
from .task_state_control import TaskStateControlMixin
from .recovery_control import (
    commit_recovery_continuation,
    prepare_and_verify_recovery,
)
from .task_identity import task_request_digest
from ..capacity import CapacityLimits, LocalCapacityController

class LocalTaskRuntime(TaskStateControlMixin, RuntimeTaskRuntimePort):
    """Durable, bounded-concurrency in-process runtime."""

    def __init__(
        self,
        *,
        lease_seconds: float = 3600.0,
        owner: Optional[str] = None,
        state_path: Optional[Path] = None,
        redactor: Optional[SecretRedactor] = None,
        autoload: bool = True,
        max_concurrency: int = 2,
        max_queue_size: int = 100,
        default_timeout_seconds: Optional[float] = None,
        event_journal_path: Optional[Path] = None,
        recovery_verifier: Optional[TaskRecoveryVerifierPort] = None,
        fence_store: Optional[ExecutionFencePort] = None,
        authoritative_query: Optional[AuthoritativeObjectQueryPort] = None,
        recovery_probe: Optional[RuntimeRecoveryProbePort] = None,
        heartbeat_interval_seconds: Optional[float] = None,
        capacity_controller: Optional[LocalCapacityController] = None,
        state_object_catalog: object | None = None,
        state_pointer_store: object | None = None,
        commit_coordinator: LocalCrossStoreCommitCoordinator | None = None,
    ) -> None:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds 必须大于 0")
        self.lease_seconds = float(lease_seconds)
        self.owner = owner or f"local:{os.getpid()}:{id(self):x}"
        self.state_path = Path(state_path) if state_path is not None else None
        self.redactor = redactor
        self.max_concurrency = max(1, int(max_concurrency))
        self.max_queue_size = max(0, int(max_queue_size))
        self.default_timeout_seconds = (
            max(0.001, float(default_timeout_seconds))
            if default_timeout_seconds is not None else None
        )
        self._semaphore = asyncio.Semaphore(self.max_concurrency)
        self._states: dict[str, RuntimeTaskState] = {}
        self._task_specs: dict[str, RuntimeTask] = {}
        self._executors: dict[str, RuntimeTaskExecutorPort] = {}
        self._tasks: dict[str, asyncio.Task[str]] = {}
        self._completions: dict[str, asyncio.Future[str]] = {}
        self._handles: dict[str, LocalRuntimeTaskHandle] = {}
        self._idempotency: dict[str, str] = {}
        self._closed = False
        self.last_persist_error = ""
        self.recovered_task_ids: tuple[str, ...] = ()
        self._preserve_on_cancel = False
        self.recovery_verifier = recovery_verifier
        self.fence_store = fence_store
        self.authoritative_query = authoritative_query
        self.recovery_probe = recovery_probe
        self.capacity = capacity_controller or LocalCapacityController(
            CapacityLimits(
                max_active_tasks=self.max_concurrency,
                max_queued_tasks=self.max_queue_size,
            ))
        self.state_object_catalog = state_object_catalog
        self.state_pointer_store = state_pointer_store
        self.commit_coordinator = commit_coordinator
        self.heartbeat_interval_seconds = (
            max(0.01, float(heartbeat_interval_seconds))
            if heartbeat_interval_seconds is not None
            else max(0.01, self.lease_seconds / 3.0)
        )
        journal_path = (
            Path(event_journal_path)
            if event_journal_path is not None
            else (
                self.state_path.with_name(
                    self.state_path.name + ".events.jsonl")
                if self.state_path is not None else None
            )
        )
        self.events = LocalTaskEventJournal(
            journal_path, redactor=redactor)
        self._counter = count(1)
        self._persisted_sequences: dict[str, int] = {}
        self._capacity_finalized: set[str] = set()
        self._heartbeat_task: Optional[asyncio.Task[None]] = None
        if autoload:
            self._load()

    @property
    def active_task_id(self) -> str:
        running = [
            task_id for task_id, state in self._states.items()
            if state.status is RuntimeTaskStatus.RUNNING
        ]
        return running[0] if running else ""

    @property
    def active_task_ids(self) -> tuple[str, ...]:
        return tuple(
            task_id for task_id, state in self._states.items()
            if state.status is RuntimeTaskStatus.RUNNING
        )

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
        queued = sum(
            1 for state in self._states.values()
            if state.status in {
                RuntimeTaskStatus.QUEUED,
                RuntimeTaskStatus.RETRYING,
                RuntimeTaskStatus.RUNNING,
            }
        )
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
        active = sum(
            1 for state in self._states.values()
            if state.status in {
                RuntimeTaskStatus.RUNNING,
                RuntimeTaskStatus.RETRYING,
            }
        )
        decision = self.capacity.admit(
            task_id=task_id,
            tenant_id=task.identity.tenant_id,
            active=active,
            queued=queued,
            ready=0,
            submitted_at=submitted_at,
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
            root_task_id=root_task_id,
            creator=task.creator or task.identity.principal_id,
            executor=task.executor or self.owner,
        )
        self._task_specs[task_id] = task
        self._executors[task_id] = executor
        self._completions[task_id] = (
            asyncio.get_running_loop().create_future())
        self._states[task_id] = self._new_queued_state(task_id, task)
        self.capacity.record_stage(task_id, TaskReadyStage.SUBMITTED)
        self.capacity.record_stage(task_id, TaskReadyStage.QUEUED)
        if task.idempotency_key:
            self._idempotency[task.idempotency_key] = task_id
        handle = LocalRuntimeTaskHandle(self, task_id, task.turn_id)
        self._handles[task_id] = handle
        persisted = self._persist()
        queued_state = self._states[task_id]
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

    async def recover(
        self,
        task_id: str,
        executor: RuntimeTaskExecutorPort,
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
            RuntimeTaskStatus.WAITING_STORAGE,
        }:
            raise RuntimeError(
                "只有 interrupted/paused/waiting_storage task 可恢复，"
                f"当前为 {state.status.value}")
        state = self._acquire_recovery_fence(task_id, task, state)
        self._states[task_id] = state
        if not self._persist():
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
        decision = await prepare_and_verify_recovery(
            self,
            task_id, task, state, executor)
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
            self._persist()
            raise RuntimeTaskRecoveryBlocked(decision)
        state = commit_recovery_continuation(
            self,
            task_id, state, decision.continuation)
        self._executors[task_id] = executor
        self._reset_completion(task_id)
        self._states[task_id] = replace(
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
        handle = self._handles.get(task_id)
        if handle is None:
            handle = LocalRuntimeTaskHandle(self, task_id, task.turn_id)
            self._handles[task_id] = handle
        if not self._persist():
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

    async def recover_latest(
        self,
        executor: RuntimeTaskExecutorPort,
    ) -> Optional[RuntimeTaskHandle]:
        interrupted = [
            state for state in self._states.values()
            if state.status in {
                RuntimeTaskStatus.INTERRUPTED,
                RuntimeTaskStatus.WAITING_STORAGE,
            }
        ]
        if not interrupted:
            return None
        latest = max(interrupted, key=lambda item: item.updated_at)
        return await self.recover(latest.task_id, executor)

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
        if not self._persist():
            self._mark_waiting_storage(task_id, self.last_persist_error)
            return False
        self._trace_runtime_event(
            task_id,
            "recovery_fence_acquired",
            self._fence_trace_payload(state),
        )
        decision = await prepare_and_verify_recovery(
            self,
            task_id, task_spec, state, executor)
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
            self._persist()
            return False
        state = commit_recovery_continuation(
            self,
            task_id, state, decision.continuation)
        handle = self._handles.get(task_id)
        if handle is None:
            handle = LocalRuntimeTaskHandle(self, task_id, task_spec.turn_id)
            self._handles[task_id] = handle
        self._ensure_completion(task_id)
        self._states[task_id] = replace(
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
        if not self._persist():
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
        task = self._tasks.get(task_id)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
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
        self._persist()
        self._cancel_completion(task_id)
        self._finalize_execution(task_id)
        return True

    def inspect(self, task_id: str) -> RuntimeTaskState:
        try:
            return self._states[task_id]
        except KeyError as exc:
            raise KeyError(f"未知 runtime task: {task_id}") from exc

    def task(self, task_id: str) -> RuntimeTask:
        try:
            return self._task_specs[task_id]
        except KeyError as exc:
            raise KeyError(f"未知 runtime task: {task_id}") from exc

    def list_tasks(self) -> tuple[RuntimeTaskState, ...]:
        return tuple(sorted(
            self._states.values(),
            key=lambda item: item.updated_at,
            reverse=True,
        ))

    def record_ready_stage(
        self,
        task_id: str,
        stage: TaskReadyStage | str,
        *,
        metadata: Mapping[str, object] | None = None,
    ) -> TaskReadyTimeline | None:
        timeline = self.capacity.record_stage(
            task_id, stage, metadata=metadata)
        if timeline is not None:
            cursor = self._append_trace(
                task_id,
                "task_ready_stage",
                {
                    "stage": TaskReadyStage(stage).value,
                    **dict(metadata or {}),
                },
            )
            if cursor is not None:
                self._persist()
        return timeline

    def task_ready_timeline(self, task_id: str) -> TaskReadyTimeline | None:
        return self.capacity.timeline(task_id)

    def capacity_snapshot(
        self,
        *,
        environment_ready: int = 0,
        per_template_ready: Mapping[str, int] | None = None,
        extra_resources: tuple[CapacityResourceSnapshot, ...] = (),
        env_metrics: Mapping[str, float] | None = None,
    ) -> CapacitySnapshot:
        task_active = sum(
            1 for item in self._states.values()
            if item.status is RuntimeTaskStatus.RUNNING
        )
        task_queued = sum(
            1 for item in self._states.values()
            if item.status in {
                RuntimeTaskStatus.QUEUED,
                RuntimeTaskStatus.RETRYING,
            }
        )
        queued_times = [
            item.updated_at for item in self._states.values()
            if item.status in {
                RuntimeTaskStatus.QUEUED,
                RuntimeTaskStatus.RETRYING,
            }
        ]
        return self.capacity.snapshot(
            task_active=task_active,
            task_queued=task_queued,
            environment_ready=environment_ready,
            oldest_queue_wait_ms=(
                max(0, int((time.time() - min(queued_times)) * 1000))
                if queued_times else 0
            ),
            per_template_ready=per_template_ready,
            extra_resources=extra_resources,
            env_metrics=env_metrics,
        )

    def begin_drain(self) -> None:
        self.capacity.begin_drain()

    async def drain(self, timeout_seconds: float = 30.0) -> tuple[str, ...]:
        self.capacity.begin_drain()
        tasks = [
            task for task in self._tasks.values()
            if not task.done()
        ]
        if tasks:
            done, pending = await asyncio.wait(
                tasks, timeout=max(0.0, float(timeout_seconds)))
            del done
            if pending:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        interrupted = await self.preserve_for_restart()
        self.capacity.mark_closed()
        return interrupted

    async def wait(self, task_id: str) -> str:
        completion = self._completions.get(task_id)
        if completion is None:
            state = self.inspect(task_id)
            completion = asyncio.get_running_loop().create_future()
            if state.status.terminal:
                completion.set_result("")
            self._completions[task_id] = completion
        return await asyncio.shield(completion)

    def is_done(self, task_id: str) -> bool:
        completion = self._completions.get(task_id)
        if completion is not None:
            return completion.done()
        state = self._states.get(task_id)
        return state is not None and state.status.terminal

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            await asyncio.gather(
                self._heartbeat_task, return_exceptions=True)
            self._heartbeat_task = None
        for task_id, state in list(self._states.items()):
            if not state.status.terminal:
                await self.cancel(task_id)
        self.capacity.mark_closed()
        self._persist()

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
            self._persist()
            for task_id in interrupted:
                state = self._states.get(task_id)
                if state is not None:
                    self._revoke_fence(task_id, state)
        return tuple(sorted(interrupted))

    def _schedule(
        self,
        handle: LocalRuntimeTaskHandle,
        task: RuntimeTask,
    ) -> None:
        existing = self._tasks.get(handle.task_id)
        if existing is not None and not existing.done():
            return
        asyncio_task = asyncio.get_running_loop().create_task(
            self._run_task(handle.task_id, task),
            name=f"krelcode-task-{handle.task_id}",
        )
        self._tasks[handle.task_id] = asyncio_task
        handle.set_task(asyncio_task)

    async def _run_task(self, task_id: str, task: RuntimeTask) -> str:
        acquired = False
        executor = self._executors.get(task_id)
        if executor is None:
            self._fail_task(task_id, RuntimeError("Executor 未注册"))
            return ""
        try:
            await self._semaphore.acquire()
            acquired = True
            self.capacity.record_stage(
                task_id, TaskReadyStage.DEQUEUED)
            state = self.inspect(task_id)
            if state.status is RuntimeTaskStatus.PAUSED:
                return ""
            self._transition(
                task_id,
                RuntimeTaskStatus.RUNNING,
                lease=state.lease,
                started_at=state.started_at or time.time(),
            )
            max_attempts = max(1, task.retry_policy.max_attempts)
            while True:
                state = self.inspect(task_id)
                attempt = state.attempts + 1
                self._states[task_id] = replace(
                    state,
                    attempts=attempt,
                    sequence=state.sequence + 1,
                    updated_at=time.time(),
                )
                effective_task = replace(
                    task,
                    resume_from=state.checkpoint or task.resume_from,
                    continuation=state.continuation or task.continuation,
                    workspace_id=state.workspace_id,
                    execution_epoch=state.execution_epoch,
                    fence_token=state.fence_token,
                    environment_template_id=state.environment_template_id,
                    environment_template_version=(
                        state.environment_template_version),
                    environment_template_digest=(
                        state.environment_template_digest),
                    dependency_lock_digest=state.dependency_lock_digest,
                    base_snapshot_id=state.base_snapshot_id,
                    reset_generation=state.reset_generation,
                    capability_grant=state.capability_grant,
                )
                try:
                    if effective_task.sandbox.environment is None:
                        self.record_ready_stage(
                            task_id,
                            TaskReadyStage.COMMAND_CHANNEL_READY,
                        )
                        self.record_ready_stage(
                            task_id,
                            TaskReadyStage.FIRST_TOOL_EXECUTABLE,
                        )
                    timeout = self._remaining_timeout(state)
                    result = await asyncio.wait_for(
                        executor.execute(effective_task),
                        timeout=timeout,
                    )
                except asyncio.CancelledError:
                    current = self.inspect(task_id)
                    if current.status is RuntimeTaskStatus.PAUSED:
                        return ""
                    if current.status is RuntimeTaskStatus.INTERRUPTED:
                        return ""
                    if self._preserve_on_cancel:
                        self._transition(
                            task_id,
                            RuntimeTaskStatus.INTERRUPTED,
                            lease=None,
                            error="daemon shutdown preserved task for recovery",
                        )
                        self._cancel_completion(task_id)
                        raise
                    if current.status is not RuntimeTaskStatus.CANCELLING:
                        self._transition(
                            task_id,
                            RuntimeTaskStatus.CANCELLED,
                            lease=None,
                        )
                    self._cancel_completion(task_id)
                    self._finalize_execution(task_id)
                    raise
                except (asyncio.TimeoutError, RuntimeTaskTimeout) as exc:
                    if (
                        attempt < max_attempts
                        and task.retry_policy.retry_on_timeout
                    ):
                        blocked = self.side_effect_retry_error(task_id)
                        if blocked is not None:
                            self._fail_task(task_id, blocked)
                            return ""
                        self._transition(
                            task_id,
                            RuntimeTaskStatus.RETRYING,
                            lease=None,
                            error=str(exc),
                        )
                        await asyncio.sleep(task.retry_policy.delay_for(attempt))
                        self._transition(
                            task_id,
                            RuntimeTaskStatus.RUNNING,
                            lease=self._lease_for_state(task_id, state),
                        )
                        continue
                    error = RuntimeTaskTimeout(
                        f"task exceeded deadline after {attempt} attempt(s)")
                    self._transition(
                        task_id,
                        RuntimeTaskStatus.TIMED_OUT,
                        lease=None,
                        error=str(error),
                    )
                    self._set_error_info(task_id, error)
                    self._set_completion_exception(task_id, error)
                    self._finalize_execution(task_id)
                    return ""
                except Exception as exc:
                    if (
                        attempt < max_attempts
                        and task.retry_policy.retry_on_failure
                    ):
                        blocked = self.side_effect_retry_error(task_id)
                        if blocked is not None:
                            self._fail_task(task_id, blocked)
                            return ""
                        self._transition(
                            task_id,
                            RuntimeTaskStatus.RETRYING,
                            lease=None,
                            error=f"{type(exc).__name__}: {exc}",
                        )
                        await asyncio.sleep(task.retry_policy.delay_for(attempt))
                        self._transition(
                            task_id,
                            RuntimeTaskStatus.RUNNING,
                            lease=self._lease_for_state(task_id, state),
                        )
                        continue
                    self._transition(
                        task_id,
                        RuntimeTaskStatus.FAILED,
                        lease=None,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    self._set_error_info(task_id, exc)
                    self._set_completion_exception(task_id, exc)
                    self._finalize_execution(task_id)
                    return ""
                self._transition(
                    task_id,
                    RuntimeTaskStatus.COMPLETED,
                    lease=None,
                )
                digest = hashlib.sha256(
                    str(result).encode("utf-8")).hexdigest()
                self.record_result(task_id, TaskResultLocation(
                    kind="inline",
                    uri=f"task:{task_id}:result",
                    digest=digest,
                    summary=str(result)[:2_000],
                ))
                self._set_completion_result(task_id, result)
                self._finalize_execution(task_id)
                return result
        except asyncio.CancelledError:
            current = self.inspect(task_id)
            if current.status is RuntimeTaskStatus.PAUSED:
                return ""
            raise
        finally:
            if acquired:
                self._semaphore.release()
            if self.is_done(task_id):
                self._tasks.pop(task_id, None)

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
            lease=lease,
            sequence=1,
            deadline_at=deadline_at,
            parent_task_id=task.parent_task_id, root_task_id=task.root_task_id,
            creator=task.creator,
            executor=task.executor,
            continuation=task.continuation,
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
            updated_at=now,
        )
        self.register_task_state_object(state)
        return state

    def register_task_state_object(
        self,
        state: RuntimeTaskState,
        *,
        kind: StateObjectKind | str = StateObjectKind.TASK_STATE,
        object_id: str = "",
    ) -> StateObjectManifest | None:
        catalog = self.state_object_catalog
        put = getattr(catalog, "put", None)
        if not callable(put):
            return None
        manifest = StateObjectManifest(
            object_id=object_id or f"{state.task_id}:state:{state.sequence}",
            object_kind=kind,
            scope=StateScope.TASK,
            tenant_id=(
                self._task_specs[state.task_id].identity.tenant_id
                if state.task_id in self._task_specs else ""),
            principal_id=(
                self._task_specs[state.task_id].identity.principal_id
                if state.task_id in self._task_specs else ""),
            task_id=state.task_id,
            owner=self.owner,
            source="task_runtime",
            version=str(state.sequence),
            generation=state.execution_epoch,
            digest=hashlib.sha256(
                json.dumps(
                    state_to_mapping(state),
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ).encode("utf-8")
            ).hexdigest(),
            status=StateObjectStatus.ACTIVE,
            consistency_class=StateConsistencyClass.CAS,
            physical_backend="task_state_store",
            resource_ref=ResourceRef(
                ref_id="",
                kind=ResourceKind.STATE,
                stable_id=object_id or f"{state.task_id}:state:{state.sequence}",
                version=str(state.sequence),
                task_id=state.task_id,
                storage_backend="task_state_store",
            ),
            metadata={"task_status": state.status.value},
        )
        return cast(StateObjectManifest, put(manifest))

    def register_checkpoint_object(
        self,
        checkpoint: RuntimeCheckpointRef,
        state: RuntimeTaskState,
    ) -> StateObjectManifest | None:
        catalog = self.state_object_catalog
        put = getattr(catalog, "put", None)
        if not callable(put):
            return None
        task = self._task_specs.get(state.task_id)
        return cast(StateObjectManifest, put(StateObjectManifest(
            object_id=checkpoint.checkpoint_id,
            object_kind=StateObjectKind.CHECKPOINT,
            scope=StateScope.TASK,
            tenant_id=task.identity.tenant_id if task is not None else "",
            principal_id=(
                task.identity.principal_id if task is not None else ""),
            task_id=state.task_id,
            owner=self.owner,
            source="context_checkpoint",
            version=checkpoint.kind,
            generation=state.execution_epoch,
            digest=checkpoint.digest,
            consistency_class=StateConsistencyClass.CAS,
            physical_backend="checkpoint_store",
            resource_ref=ResourceRef(
                ref_id="",
                kind=ResourceKind.CHECKPOINT,
                stable_id=checkpoint.checkpoint_id,
                version=checkpoint.kind,
                digest=checkpoint.digest,
                uri=f"checkpoint:{checkpoint.checkpoint_id}",
                task_id=state.task_id,
                storage_backend="checkpoint_store",
            ),
            metadata={
                "safe_to_resume": checkpoint.safe_to_resume,
                "state_snapshot_id": checkpoint.state_snapshot_id,
            },
        )))

    def update_state_pointer(
        self,
        task_id: str,
        **changes: object,
    ) -> StatePointer | None:
        store = self.state_pointer_store
        if store is None:
            return None
        state = self.inspect(task_id)
        task = self._task_specs.get(task_id)
        values = {
            "tenant_id": task.identity.tenant_id if task is not None else "",
            "principal_id": (
                task.identity.principal_id if task is not None else ""),
            "project_id": str(
                task.metadata.get("project_id")
                if task is not None else ""),
            "workspace_id": state.workspace_id,
            "execution_epoch": state.execution_epoch,
            "fence_token": state.fence_token,
            "state_sequence": state.sequence,
            "event_cursor": state.event_cursor.sequence,
            "checkpoint_id": (
                state.checkpoint.checkpoint_id
                if state.checkpoint is not None else ""),
            "state_object_manifest_digest": hashlib.sha256(
                json.dumps(
                    state_to_mapping(state),
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ).encode("utf-8")
            ).hexdigest(),
            "committed_at": time.time(),
            **changes,
        }
        get = getattr(store, "get", None)
        current = get(task_id) if callable(get) else None
        if current is None:
            commit = getattr(store, "commit", None)
            if not callable(commit):
                return None
            return cast(StatePointer, commit(StatePointer(
                pointer_id="",
                task_id=task_id,
                **cast(Any, values),
            )))
        update = getattr(store, "update", None)
        if not callable(update):
            return None
        return cast(StatePointer, update(task_id, **values))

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
            lease = replace(
                lease,
                workspace_id=workspace_id,
                heartbeat_at=time.time(),
            )
            return replace(
                state,
                workspace_id=workspace_id,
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
        return allowed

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
                self._persist()
                for state in changed:
                    self._append_trace(
                        state.task_id,
                        "lease_renewed",
                        self._fence_trace_payload(state),
                    )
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
        return replace(
            state,
            lease=renewed_lease,
            heartbeat_at=heartbeat_at,
            worker_id=self.owner,
            sequence=state.sequence + 1,
            updated_at=now,
        )

    def _mark_waiting_storage(self, task_id: str, error: str) -> None:
        state = self._states.get(task_id)
        if state is None or state.status.terminal:
            return
        info = classify_task_error(
            error or "runtime storage unavailable")
        self._states[task_id] = replace(
            state,
            status=RuntimeTaskStatus.WAITING_STORAGE,
            error=info.message,
            error_info=info,
            sequence=state.sequence + 1,
            updated_at=time.time(),
        )
        self._append_trace(
            task_id,
            "waiting_storage",
            {
                "error": info.message,
                "retryable": info.retryable,
                "execution_epoch": state.execution_epoch,
                "fence_token": state.fence_token,
            },
        )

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
        self._states[task_id] = replace(
            state,
            status=RuntimeTaskStatus.INTERRUPTED,
            error=info.message,
            error_info=info,
            lease=None,
            sequence=state.sequence + 1,
            updated_at=time.time(),
        )
        self._append_trace(
            task_id,
            "execution_fence_lost",
            {
                "reason": reason,
                "execution_epoch": state.execution_epoch,
                "fence_token": state.fence_token,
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

    def _trace_runtime_event(
        self,
        task_id: str,
        event_type: str,
        payload: Mapping[str, object],
    ) -> bool:
        cursor = self._append_trace(task_id, event_type, payload)
        if cursor is None:
            return False
        return self._persist()

    def _append_trace(
        self,
        task_id: str,
        event_type: str,
        payload: Mapping[str, object],
    ) -> Optional[object]:
        state = self._states.get(task_id)
        if state is None:
            return None
        try:
            cursor = self.events.append(
                task_id,
                {
                    "type": event_type,
                    "plane": "execution",
                    "component": "agent_runtime",
                    "responsibility_manifest_digest": (
                        state.responsibility_manifest.digest
                        if state.responsibility_manifest is not None else ""),
                    "execution_topology_digest": (
                        state.execution_topology.digest
                        if state.execution_topology is not None else ""),
                    "capability_grant_digest": (
                        state.capability_grant.digest
                        if state.capability_grant is not None else ""),
                    "execution_epoch": state.execution_epoch,
                    "fence_token": state.fence_token,
                    **dict(payload),
                },
                event_type=event_type,
                parent_task_id=state.parent_task_id,
            )
        except (OSError, RuntimeError, TypeError, ValueError):
            return None
        self._states[task_id] = replace(
            state,
            event_cursor=cursor,
            updated_at=time.time(),
        )
        return cursor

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
            self._append_trace(
                task_id,
                "execution_fence_revoked",
                self._fence_trace_payload(state),
            )
        except Exception:
            return

    def _transition(
        self,
        task_id: str,
        status: RuntimeTaskStatus,
        *,
        lease: Optional[RuntimeLease] = None,
        error: str = "",
        started_at: Optional[float] = None,
        paused_at: Optional[float] = None,
    ) -> None:
        current = self._states[task_id]
        self._states[task_id] = replace(
            current,
            status=status,
            lease=lease,
            sequence=current.sequence + 1,
            error=error,
            started_at=current.started_at if started_at is None else started_at,
            paused_at=paused_at,
            updated_at=time.time(),
        )
        self._persist()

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
                    # Task facts are persisted by the terminal state
                    # transition. Completion coordination only advances the
                    # authoritative pointer; re-persisting here would run the
                    # commit path a second time after the loop is terminal.
                    atomic_components=("state_pointer",),
                    compensation_components=("state_pointer",),
                    derived_invalidation=(task_id,),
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
        self._persist()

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

    def _load(self) -> None:
        if self.state_path is None:
            return
        tasks, loaded_states, next_id = load_runtime_task_records(self.state_path)
        recovered: list[str] = []
        for task_id, task in tasks.items():
            state = loaded_states[task_id]
            persisted_sequence = state.sequence
            journal_cursor = self.events.cursor(task_id)
            if journal_cursor.sequence > state.event_cursor.sequence:
                state = replace(state, event_cursor=journal_cursor)
            if state.status is RuntimeTaskStatus.PAUSED:
                state = replace(state, lease=None)
            elif state.status is RuntimeTaskStatus.WAITING_STORAGE:
                state = replace(state, lease=None)
                recovered.append(task_id)
            elif not state.status.terminal:
                state = replace(
                    state,
                    status=RuntimeTaskStatus.INTERRUPTED,
                    lease=None,
                    sequence=state.sequence + 1,
                    error="runtime restarted before task completed",
                    updated_at=time.time(),
                )
                recovered.append(task_id)
            self._task_specs[task_id] = task
            self._states[task_id] = state
            self._persisted_sequences[task_id] = persisted_sequence
            if task.idempotency_key:
                self._idempotency[task.idempotency_key] = task_id
            self._handles[task_id] = LocalRuntimeTaskHandle(
                self, task_id, state.turn_id)
        self._counter = count(next_id)
        self.recovered_task_ids = tuple(sorted(recovered))
        if recovered:
            self._persist()

    def _persist(self) -> bool:
        if self.state_path is None:
            self._persisted_sequences = {
                task_id: state.sequence
                for task_id, state in self._states.items()
            }
            return True
        error = commit_runtime_task_payload(
            self.state_path,
            owner=self.owner,
            task_specs=self._task_specs,
            states=self._states,
            expected_sequences=self._persisted_sequences,
            redactor=self.redactor,
            fence_validator=self._validate_state_commit,
        )
        self.last_persist_error = error
        if error:
            self._append_trace(
                next(iter(self._states), ""),
                (
                    "state_commit_fence_rejected"
                    if (
                        error.startswith("execution_fence_violation:")
                        or error.startswith("state_cas_conflict:")
                    )
                    else "state_commit_failed"
                ),
                {"error": error},
            )
            if (
                error.startswith("execution_fence_violation:")
                or error.startswith("state_cas_conflict:")
            ):
                for task_id, state in list(self._states.items()):
                    if (
                        state.sequence
                        > self._persisted_sequences.get(task_id, 0)
                    ):
                        self._mark_fence_lost(task_id, error)
            else:
                for task_id, state in list(self._states.items()):
                    if (
                        not state.status.terminal
                        and state.sequence
                        > self._persisted_sequences.get(task_id, 0)
                    ):
                        self._mark_waiting_storage(task_id, error)
            return False
        self._persisted_sequences = {
            task_id: state.sequence
            for task_id, state in self._states.items()
        }
        for task_id, state in self._states.items():
            self._append_trace(
                task_id,
                "state_committed",
                {
                    "sequence": state.sequence,
                    "execution_epoch": state.execution_epoch,
                    "fence_token": state.fence_token,
                },
            )
        return True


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
    )


__all__ = ["LocalRuntimeTaskHandle", "LocalTaskRuntime", "RUNTIME_TASK_STATE_VERSION", "RuntimeTaskTimeout"]
