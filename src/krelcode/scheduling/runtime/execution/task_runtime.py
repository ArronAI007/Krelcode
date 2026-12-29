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
import time
import uuid
from dataclasses import replace
from itertools import count
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, cast

from krelcode.contracts.recovery import (
    SystemIncidentMode,
    SystemIncidentSnapshot,
)
from krelcode.contracts.runtime_state import RuntimeLease, RuntimeTaskStatus, TaskRecoveryBundle, validate_task_status_transition, RuntimeTaskState
from krelcode.contracts.runtime_task import DurabilityProfile, TaskPriority, RuntimeTask, TaskSubmission
from krelcode.contracts.runtime_ports import RuntimeRecoveryProbePort, RuntimeTaskExecutorPort, RuntimeTaskHandle, RuntimeTaskRuntimePort
from krelcode.contracts.capacity import (
    CapacityDecision,
    CapacityReasonCode,
    CapacityResourceSnapshot,
    CapacitySnapshot,
    TaskReadyStage,
    TaskReadyTimeline,
    TaskSchedulingClass,
)
from krelcode.contracts.checkpoint import (
    CheckpointDecision,
    CheckpointPolicy,
)
from krelcode.contracts.concurrency import ConcurrencySnapshot
from krelcode.contracts.durable_commit import DurableCommitRecord
from krelcode.contracts.state_objects import (
    CrossStoreCommitPlan,
    StatePointer,
)
from krelcode.scheduling.runtime.state_consistency import DurableCrossStoreCommitCoordinator, LocalCrossStoreCommitCoordinator
from krelcode.contracts.execution_fence import ExecutionFence, ExecutionFencePort
from krelcode.contracts.external_state import AuthoritativeObjectQueryPort
from krelcode.contracts.loop import WaitCondition, WaitKind
from krelcode.core.redact import SecretRedactor
from krelcode.contracts.task_lifecycle import (
    RuntimeStateCommit,
    TaskContinuation,
    TaskEventCursor,
    TaskRecoveryDecision,
    TaskRecoveryVerifierPort,
    TaskResultLocation,
    TaskStatusTransition,
)
from krelcode.contracts.task_lifecycle_derivation import classify_task_error
from krelcode.contracts.task_lifecycle import TaskErrorClass, TaskErrorInfo
from .task_cancel_budget import mark_pending_cancel, reap_with_budget
from .task_event_commit import defer_or_persist
from krelcode.contracts.side_effects import SideEffectStatus, TaskSideEffectRecord
from krelcode.contracts.task_notifications import (
    TaskNotificationSinkPort,
    TaskStateNotification,
)
from krelcode.contracts.task_phase import TaskPhaseDescriptor
from krelcode.contracts.waiting import WaitRecord, WaitRecordStatus, WaitRecordStorePort, WaitTimeoutAction, WakeEvent
from .task_state_store import (
    RUNTIME_TASK_STATE_VERSION,
    state_from_mapping,
    task_from_mapping,
)
from .partitioned_task_store import LocalPartitionedTaskStateStore
from .task_commit_queue import (
    LocalTaskCommitQueue,
)
from .capacity_counts import count_states, subagent_slots
from krelcode.contracts.capacity import capacity_class_for
from .fair_scheduler import ClassLimits, LocalFairTaskScheduler
from .state_tiering import LocalStateTierManager
from .task_events import LocalTaskEventJournal
from krelcode.contracts.task_errors import RuntimeCapacityExceeded, RuntimeStateCommitError, RuntimeTaskConflict, RuntimeTaskRecoveryBlocked, RuntimeTaskTimeout
from .task_handle import LocalRuntimeTaskHandle
from .task_state_control import TaskStateControlMixin
from .progress_commit import DurableProgressCoalescer
from .recovery_control import (
    commit_recovery_continuation,
    prepare_and_verify_recovery, reconcile_before_retry,
)
from .task_identity import task_request_digest
from ..capacity import CapacityLimits, LocalCapacityController

from .task_runtime_recovery import TaskRecoveryMixin
from .task_runtime_catalog import TaskCatalogMixin
from .task_runtime_leases import TaskLeaseMixin
from .task_runtime_persistence import TaskPersistenceMixin
from .task_runtime_support import TaskLifecycleMixin, TaskSubmissionMixin


class LocalTaskRuntime(
    TaskRecoveryMixin,
    TaskLeaseMixin,
    TaskCatalogMixin,
    TaskPersistenceMixin,
    TaskSubmissionMixin,
    TaskLifecycleMixin,
    TaskStateControlMixin,
    RuntimeTaskRuntimePort,
):
    """Durable, bounded-concurrency in-process runtime."""

    def __init__(
        self,
        *,
        lease_seconds: float = 3600.0,
        owner: Optional[str] = None,
        state_path: Optional[Path] = None,
        state_directory: Optional[Path] = None,
        partition_store: object | None = None,
        durability_profile: DurabilityProfile | str = (
            DurabilityProfile.BALANCED),
        commit_queue_capacity: int = 128,
        commit_workers: int = 4,
        redactor: Optional[SecretRedactor] = None,
        autoload: bool = True,
        max_concurrency: int = 2,
        max_queue_size: int = 100,
        class_limits: Optional[ClassLimits] = None,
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
        commit_coordinator: (
            DurableCrossStoreCommitCoordinator
            | LocalCrossStoreCommitCoordinator
            | None
        ) = None,
        recovery_bundle_store: object | None = None,
        checkpoint_policy: CheckpointPolicy | None = None,
        checkpoint_metrics_store: object | None = None,
        state_tier_manager: object | None = None,
        notification_sink: TaskNotificationSinkPort | None = None,
        progress_delay_seconds: float = 1.0,
        progress_batch_size: int = 8,
        wait_store: object | None = None,
        approval_case_store: object | None = None,
    ) -> None:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds 必须大于 0")
        self.lease_seconds = float(lease_seconds)
        self.owner = owner or f"local:{os.getpid()}:{id(self):x}"
        self.state_path = Path(state_path) if state_path is not None else None
        self.partition_store = (
            partition_store
            if partition_store is not None
            else LocalPartitionedTaskStateStore(state_directory)
            if state_directory is not None else None
        )
        self.durability_profile = DurabilityProfile(durability_profile)
        self.commit_queue = (
            LocalTaskCommitQueue(
                max_pending=commit_queue_capacity,
                max_workers=commit_workers,
            )
            if self.partition_store is not None else None
        )
        self.redactor = redactor
        self.max_concurrency = max(1, int(max_concurrency))
        self.max_queue_size = max(0, int(max_queue_size))
        self.default_timeout_seconds = (
            max(0.001, float(default_timeout_seconds))
            if default_timeout_seconds is not None else None
        )
        self._states: dict[str, RuntimeTaskState] = {}
        self._task_specs: dict[str, RuntimeTask] = {}
        self._executors: dict[str, RuntimeTaskExecutorPort] = {}
        self._tasks: dict[str, asyncio.Task[str]] = {}
        self._completions: dict[str, asyncio.Future[str]] = {}
        self._handles: dict[str, LocalRuntimeTaskHandle] = {}
        self._idempotency: dict[str, str] = {}
        self._event_commits: dict[str, RuntimeStateCommit] = {}
        self._closed = False
        self.last_persist_error = ""
        self.last_persist_durable = True
        self.recovered_task_ids: tuple[str, ...] = ()
        self._preserve_on_cancel = False
        self.recovery_verifier = recovery_verifier
        self.fence_store = fence_store
        self.authoritative_query = authoritative_query
        self.side_effect_reconcile_queries = 0
        self.side_effect_reconcile_failures = 0
        self.side_effect_reconcile_recovered = 0
        self.recovery_probe = recovery_probe
        self.notification_sink = notification_sink
        self.last_notification_error = ""
        self.progress_coalescer = DurableProgressCoalescer(
            self._record_progress_event,
            delay_seconds=progress_delay_seconds,
            batch_size=progress_batch_size,
        )
        self.wait_store = wait_store
        self.approval_case_store = approval_case_store
        self.capacity = capacity_controller or LocalCapacityController(
            CapacityLimits(
                max_active_tasks=self.max_concurrency, max_queued_tasks=self.max_queue_size,
                max_subagents=subagent_slots(class_limits) or 8,
            ))
        self._fair_scheduler = LocalFairTaskScheduler(
            max_active=self.max_concurrency,
            background_reserved_slots=(
                1 if self.max_concurrency > 1 else 0),
            class_limits=class_limits,
        )
        self.state_object_catalog = state_object_catalog
        self.state_pointer_store = state_pointer_store
        self.commit_coordinator = commit_coordinator
        self.recovery_bundle_store = recovery_bundle_store
        self.checkpoint_policy = checkpoint_policy or CheckpointPolicy()
        self.checkpoint_metrics_store = checkpoint_metrics_store
        self.state_tier_manager = (
            state_tier_manager
            if state_tier_manager is not None
            else LocalStateTierManager(
                Path(state_directory).parent / "state-tiers")
            if state_directory is not None else None
        )
        self.object_reference_registry: object | None = None
        self.fence_acquired_callback: (
            Callable[[RuntimeTaskState], None] | None) = None
        self.fence_heartbeat_callback: (
            Callable[[RuntimeTaskState], None] | None) = None
        self.last_checkpoint_decision: CheckpointDecision | None = None
        self.last_checkpoint_error = ""
        self.last_load_error = ""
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
                if self.state_path is not None
                else (
                    Path(state_directory).parent / "task-events.jsonl"
                    if state_directory is not None else None
                )
            )
        )
        self.events = LocalTaskEventJournal(
            journal_path, redactor=redactor)
        self._counter = count(1)
        self._persisted_sequences: dict[str, int] = {}
        self._capacity_finalized: set[str] = set()
        self._heartbeat_task: Optional[asyncio.Task[None]] = None
        self.recovered_commit_ids: tuple[str, ...] = ()
        if autoload:
            self._load()
            self.recover_pending_commits()

    def record_side_effect_reconcile(self, outcome: str) -> None:
        """累计权威副作用对账结果：ok / recovered / failure（只读指标）。"""
        self.side_effect_reconcile_queries += 1
        if outcome == "failure":
            self.side_effect_reconcile_failures += 1
        elif outcome == "recovered":
            self.side_effect_reconcile_recovered += 1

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

    def record_progress(
        self,
        task_id: str,
        payload: Mapping[str, object],
        *,
        event_type: str = "task_progress",
        key: str = "",
    ) -> int:
        self.inspect(task_id)
        return self.progress_coalescer.offer(
            task_id,
            payload,
            event_type=event_type,
            key=key,
        )

    def flush_progress(self, task_id: str = "") -> int:
        if task_id:
            self.inspect(task_id)
        return self.progress_coalescer.flush(task_id)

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
                if self._persist():
                    self._sync_state_pointer(task_id, cursor)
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
        storage_metrics: dict[str, float] = {}
        if self.commit_queue is not None:
            storage_metrics.update(self.commit_queue.stats())
        event_stats = getattr(self.events, "stats", None)
        if callable(event_stats):
            storage_metrics.update({
                f"event_{key}": float(value)
                for key, value in event_stats().items()
            })
        storage_metrics["storage_pressure"] = (
            self.capacity.storage_pressure)
        storage_metrics.update({
            f"scheduler_{key}": float(value)
            for key, value in self._fair_scheduler.snapshot().items()
        })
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
            fairness=self._fair_scheduler.fairness_snapshot(),
            env_metrics={**storage_metrics, **dict(env_metrics or {})},
        )

    def concurrency_snapshot(self) -> ConcurrencySnapshot:
        queued = sum(
            1 for state in self._states.values()
            if state.status in {
                RuntimeTaskStatus.QUEUED,
                RuntimeTaskStatus.RETRYING,
            }
        )
        active_leases = sum(
            1 for state in self._states.values()
            if state.lease is not None and not state.status.terminal
        )
        return ConcurrencySnapshot(
            runtime_queued_tasks=queued,
            runtime_active_leases=active_leases,
            fairness=self._fair_scheduler.fairness_snapshot(),
            metadata={
                "scope": "all_runtime_tasks",
                "active_lease_definition": (
                    "nonterminal task with a runtime lease"),
            },
        )

    def begin_drain(self) -> None:
        self.capacity.begin_drain()

    def transition_incident(
        self,
        mode: SystemIncidentMode | str,
        *,
        reason: str = "",
    ) -> SystemIncidentSnapshot:
        return self.capacity.transition_incident(mode, reason=reason)

    def incident_snapshot(self) -> SystemIncidentSnapshot:
        return self.capacity.incident_snapshot()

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
        self._persist(force=True)
        if self.commit_queue is not None:
            self.commit_queue.flush()

    async def _run_task(self, task_id: str, task: RuntimeTask) -> str:
        acquired = False
        executor = self._executors.get(task_id)
        if executor is None:
            self._fail_task(task_id, RuntimeError("Executor 未注册"))
            return ""
        try:
            await self._fair_scheduler.acquire(
                task_id,
                scheduling_class=self._scheduling_class(task),
                attribution=task.attribution,
                priority=task.priority,
                capacity_class=capacity_class_for(task.metadata),
            )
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
                    phase=state.phase or task.phase,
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
                        blocked = await reconcile_before_retry(self, task_id)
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
                        blocked = await reconcile_before_retry(self, task_id)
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
                await self._fair_scheduler.release(
                    task_id,
                    scheduling_class=self._scheduling_class(task),
                    attribution=task.attribution,
                    priority=task.priority,
                    capacity_class=capacity_class_for(task.metadata),
                )
            if self.is_done(task_id):
                self._tasks.pop(task_id, None)

# re-exported from .task_runtime_support (public surface preserved)
from .task_runtime_support import (
    _capability_grant_for_task as _capability_grant_for_task,
    _wait_resume_budget_check as _wait_resume_budget_check,
)



__all__ = ["LocalRuntimeTaskHandle", "LocalTaskRuntime", "RUNTIME_TASK_STATE_VERSION", "RuntimeTaskTimeout"]
