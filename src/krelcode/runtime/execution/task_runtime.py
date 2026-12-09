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
from functools import partial
from itertools import count
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, cast

from krelcode.contracts.runtime_state import RuntimeLease, RuntimeTaskStatus, TaskRecoveryBundle, validate_task_status_transition, RuntimeCheckpointRef, RuntimeTaskState
from krelcode.contracts.runtime_task import DurabilityProfile, TaskPriority, RuntimeTask, TaskSubmission
from krelcode.contracts.runtime_state import TASK_STATUS_TRANSITIONS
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
    CheckpointMetrics,
    CheckpointMetricsSummary,
    CheckpointPolicy,
    CheckpointPruneResult,
    CheckpointRetentionPolicy,
    CheckpointTrigger,
    IncrementalCheckpointDecision,
)
from krelcode.contracts.checkpoint_derivation import decide_incremental_checkpoint
from krelcode.contracts.concurrency import ConcurrencySnapshot
from krelcode.contracts.architecture import (
    ExecutionLocation,
    ResourceKind,
    ResourceRef,
)
from krelcode.contracts.isolation import TaskCapabilityGrant
from krelcode.contracts.memory_governance import MemoryAccessGrant
from krelcode.contracts.catalog import MetadataVisibility, PolicyRef
from krelcode.contracts.durable_commit import DurableCommitRecord
from krelcode.contracts.state_objects import (
    CrossStoreCommitPlan,
    RebuildCostClass,
    StateConsistencyClass,
    StateObjectKind,
    StateObjectManifest,
    StateObjectStatus,
    StatePointer,
    StateScope,
)
from krelcode.runtime.state_consistency import (
    DurableCrossStoreCommitCoordinator,
    LocalCrossStoreCommitCoordinator,
)
from krelcode.contracts.execution_fence import ExecutionFence, ExecutionFenceAcquireMode, ExecutionFencePort, FenceConflictError
from krelcode.contracts.external_state import AuthoritativeObjectQueryPort
from krelcode.contracts.workspace_control import (
    WorkspaceFencingEvent,
    WorkspaceFencingEventType,
)
from krelcode.contracts.environment_models import MountMode, NetworkMode
from krelcode.contracts.loop import WaitCondition, WaitKind
from krelcode.core.redact import SecretRedactor
from krelcode.contracts.task_lifecycle import (
    RuntimeStateCommit,
    TaskContinuation,
    TaskEventCursor,
    TaskRecoveryCheck,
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
from krelcode.contracts.side_effects_derivation import evaluate_side_effect_replay
from krelcode.contracts.task_notifications import (
    TaskNotificationSinkPort,
    TaskStateNotification,
)
from krelcode.contracts.task_phase import TaskPhaseDescriptor
from krelcode.contracts.waiting import WaitRecord, WaitRecordStatus, WaitRecordStorePort, WaitTimeoutAction, WakeEvent
from .task_state_store import (
    RUNTIME_TASK_STATE_VERSION,
    RuntimeStateStoreCorrupted,
    commit_runtime_task_payload,
    load_runtime_task_records,
    state_from_mapping,
    state_to_mapping,
    task_from_mapping,
    task_to_mapping,
)
from .partitioned_task_store import LocalPartitionedTaskStateStore
from .task_commit_queue import (
    LocalTaskCommitQueue,
    TaskCommitOperation,
    TaskCommitQueueFull,
)
from .capacity_counts import count_states, subagent_slots
from krelcode.contracts.capacity import capacity_class_for
from .fair_scheduler import LocalFairTaskScheduler
from .state_tiering import LocalStateTierManager
from .task_events import LocalTaskEventJournal
from .wait_gate import (
    PendingWaitGateAction,
    evaluate_pending_wait_gate,
)
from .task_rebuild import (
    TaskRebuildAction,
    TaskSchedulableRebuildResult,
    TaskSchedulingRebuildPolicy,
)
from ...contracts.task_errors import RuntimeCapacityExceeded, RuntimeSideEffectRecoveryRequired, RuntimeStateCommitError, RuntimeTaskConflict, RuntimeTaskRecoveryBlocked, RuntimeTaskTimeout
from .task_handle import LocalRuntimeTaskHandle
from .task_state_control import TaskStateControlMixin
from .progress_commit import DurableProgressCoalescer
from .recovery_control import (
    commit_recovery_continuation,
    prepare_and_verify_recovery,
)
from .task_identity import task_request_digest
from ..capacity import CapacityLimits, LocalCapacityController

from .task_runtime_recovery import TaskRecoveryMixin


class LocalTaskRuntime(
    TaskRecoveryMixin,
TaskStateControlMixin, RuntimeTaskRuntimePort):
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
        class_limits: Optional[object] = None,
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
            max_active_per_tenant=(
                self.capacity.limits.max_active_per_tenant),
            background_reserved_slots=(
                1 if self.max_concurrency > 1 else 0),
            class_limits=class_limits,  # type: ignore[arg-type]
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


    async def recover_latest_from_bundle(
        self,
        task_id: str,
        executor: RuntimeTaskExecutorPort,
        *,
        fence: ExecutionFence | None = None,
    ) -> RuntimeTaskHandle:
        latest_for_task = getattr(
            self.recovery_bundle_store, "latest_for_task", None)
        if not callable(latest_for_task):
            raise RuntimeError("Recovery Bundle Store 不支持最近 Bundle 查询")
        bundle = latest_for_task(task_id)
        if bundle is None:
            raise KeyError(f"任务没有可用 Recovery Bundle: {task_id}")
        return await self.recover_from_bundle(
            bundle.bundle_id, executor, fence=fence)

    def _restore_bundle_children(self, bundle: TaskRecoveryBundle) -> None:
        for item in bundle.child_tasks:
            raw_task = item.get("task")
            raw_state = item.get("state")
            if not isinstance(raw_task, Mapping) or not isinstance(
                raw_state, Mapping
            ):
                continue
            try:
                task = task_from_mapping(raw_task)
                state = state_from_mapping(raw_state)
            except (TypeError, ValueError, KeyError):
                continue
            if state.task_id in self._task_specs:
                continue
            self._task_specs[task.task_id] = task
            self._states[state.task_id] = state
            self._handles[state.task_id] = LocalRuntimeTaskHandle(
                self, state.task_id, state.turn_id)

    def _restore_bundle_waits(self, bundle: TaskRecoveryBundle) -> None:
        store = self.wait_store
        create = getattr(store, "create", None)
        if not callable(create):
            return
        for item in bundle.wait_records:
            try:
                record = WaitRecord.from_mapping(item)
                create(record)
            except (TypeError, ValueError, KeyError):
                continue

    def _backup_corrupt_state_store(self, task_id: str = "") -> None:
        quarantine = getattr(self.partition_store, "quarantine", None)
        if callable(quarantine) and task_id:
            quarantine(task_id)
            return
        if self.state_path is None or not self.state_path.is_file():
            return
        backup = self.state_path.with_suffix(
            self.state_path.suffix
            + f".corrupt-{int(time.time())}")
        try:
            self.state_path.replace(backup)
        except OSError:
            pass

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

    def _record_progress_event(
        self,
        task_id: str,
        payload: Mapping[str, object],
        event_type: str,
    ) -> object:
        return self.record_event(
            task_id,
            payload,
            event_type=event_type,
            increment_state_sequence=False,
        )

    def _flush_progress_before_event(
        self,
        task_id: str,
        event_type: str,
    ) -> None:
        self.progress_coalescer.flush_before(task_id, event_type)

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

    async def _run_task(self, task_id: str, task: RuntimeTask) -> str:
        acquired = False
        executor = self._executors.get(task_id)
        if executor is None:
            self._fail_task(task_id, RuntimeError("Executor 未注册"))
            return ""
        try:
            await self._fair_scheduler.acquire(
                task_id,
                tenant_id=task.identity.tenant_id,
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
                await self._fair_scheduler.release(
                    task_id,
                    tenant_id=task.identity.tenant_id,
                    scheduling_class=self._scheduling_class(task),
                    attribution=task.attribution,
                    priority=task.priority,
                    capacity_class=capacity_class_for(task.metadata),
                )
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
        encoded = json.dumps(
            state_to_mapping(state),
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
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
            source_system="task-runtime",
            version=str(state.sequence),
            generation=state.execution_epoch,
            digest=hashlib.sha256(encoded).hexdigest(),
            size_bytes=len(encoded),
            rebuildable=False,
            rebuild_cost_class=RebuildCostClass.NONE,
            retention_rule_id="task:state",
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

    def _register_task_catalog_objects(
        self,
        state: RuntimeTaskState,
        task: RuntimeTask,
    ) -> None:
        catalog = self.state_object_catalog
        put = getattr(catalog, "put", None)
        if not callable(put):
            return
        grant = task.capability_grant
        metadata = grant.metadata if grant is not None else {}
        agent_id = str(
            metadata.get("agent_id", "")
            if isinstance(metadata, Mapping) else ""
        )
        tenant_id = str(getattr(grant, "tenant_id", "") or "")
        project_id = (
            task.attribution.project_id
            or str(task.metadata.get("project_id") or "")
        )
        encoded = json.dumps(
            state_to_mapping(state),
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        task_manifest = StateObjectManifest(
            object_id=task.task_id,
            object_kind=StateObjectKind.TASK_STATE,
            scope=StateScope.TASK,
            tenant_id=tenant_id,
            principal_id=task.identity.principal_id,
            project_id=project_id,
            workspace_id=task.workspace_id,
            agent_id=agent_id,
            execution_id="",
            task_id=task.task_id,
            owner=task.creator,
            source="task_runtime",
            source_system="task-runtime",
            version=str(state.sequence),
            generation=state.execution_epoch,
            digest=digest,
            size_bytes=len(encoded),
            rebuildable=False,
            rebuild_cost_class=RebuildCostClass.NONE,
            retention_rule_id="task:runtime",
            status=StateObjectStatus.ACTIVE,
            consistency_class=StateConsistencyClass.CAS,
            physical_backend="task_state_store",
            policy_ref=PolicyRef(
                policy_id="task-runtime-default",
                visibility=MetadataVisibility.PRIVATE,
                retention="task",
            ),
            metadata={
                "task_status": state.status.value,
                "root_task_id": task.root_task_id,
            },
        )
        execution_id = f"execution:{task.task_id}:{state.execution_epoch}"
        execution = StateObjectManifest(
            object_id=execution_id,
            object_kind=StateObjectKind.EXECUTION,
            scope=StateScope.TASK,
            tenant_id=tenant_id,
            principal_id=task.identity.principal_id,
            project_id=project_id,
            workspace_id=task.workspace_id,
            agent_id=agent_id,
            execution_id=execution_id,
            task_id=task.task_id,
            owner=task.executor or task.creator,
            source="execution_runtime",
            source_system="task-runtime",
            version=str(state.execution_epoch),
            generation=max(1, state.execution_epoch),
            digest=digest,
            size_bytes=len(encoded),
            rebuildable=False,
            rebuild_cost_class=RebuildCostClass.NONE,
            retention_rule_id="execution:task",
            status=StateObjectStatus.ACTIVE,
            consistency_class=StateConsistencyClass.CAS,
            physical_backend="task_state_store",
            derived_from=(task.task_id,),
            policy_ref=PolicyRef(
                policy_id="execution-runtime-default",
                visibility=MetadataVisibility.PRIVATE,
                retention="task",
            ),
            metadata={"execution_epoch": state.execution_epoch},
        )
        put(task_manifest)
        put(execution)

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
            source_system="context-checkpoint",
            version=checkpoint.kind,
            generation=state.execution_epoch,
            digest=checkpoint.digest,
            size_bytes=max(
                0,
                int(str(checkpoint.metadata.get("size_bytes") or 0)),
            ),
            rebuildable=False,
            rebuild_cost_class=RebuildCostClass.NONE,
            retention_rule_id="checkpoint:task",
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


    def request_checkpoint(
        self,
        task_id: str,
        trigger: CheckpointTrigger | str,
        *,
        reason: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> RuntimeCheckpointRef | None:
        state = self.inspect(task_id)
        store = self.recovery_bundle_store
        latest = None
        latest_for_task = getattr(store, "latest_for_task", None)
        if callable(latest_for_task):
            try:
                latest = latest_for_task(task_id)
            except Exception:
                latest = None
        policy = self.adaptive_checkpoint_policy(task_id)
        decision = policy.decide(
            trigger=trigger,
            now=time.time(),
            last_checkpoint_at=(
                latest.created_at if latest is not None else 0.0),
            last_checkpoint_event_sequence=(
                latest.event_cursor.sequence if latest is not None else 0),
            current_event_sequence=state.event_cursor.sequence,
        )
        self.last_checkpoint_decision = decision
        if not decision.should_checkpoint:
            return None
        pending = tuple(
            item.effect_id for item in state.side_effects
            if SideEffectStatus(item.status) in {
                SideEffectStatus.PENDING,
                SideEffectStatus.UNKNOWN,
                SideEffectStatus.COMPENSATION_FAILED,
            }
        )
        checkpoint = RuntimeCheckpointRef(
            checkpoint_id=f"runtime-{uuid.uuid4().hex[:16]}",
            kind="runtime",
            session_id="",
            turn_id=state.turn_id,
            task_id=task_id,
            digest="",
            safe_to_resume=not pending,
            state_snapshot_id=self.state_ref(task_id).state_id,
            environment_digest=state.environment_digest,
            pending_side_effects=pending,
            created_at=time.time(),
            metadata={
                "checkpoint_trigger": CheckpointTrigger(trigger).value,
                "checkpoint_reason": decision.reason,
                "checkpoint_decision": decision.to_dict(),
                **dict(metadata or {}),
            },
        )
        try:
            updated = self.record_checkpoint(task_id, checkpoint)
        except Exception as exc:
            self.last_checkpoint_error = (
                f"{type(exc).__name__}: {exc}")
            self._append_trace(
                task_id,
                "checkpoint_failed",
                {
                    "trigger": CheckpointTrigger(trigger).value,
                    "reason": self.last_checkpoint_error,
                },
            )
            return None
        self.last_checkpoint_error = ""
        return updated.checkpoint

    def checkpoint_metrics_summary(
        self,
        task_id: str,
    ) -> CheckpointMetricsSummary:
        summary = getattr(
            self.checkpoint_metrics_store, "summary", None)
        if callable(summary):
            return cast(
                CheckpointMetricsSummary,
                summary(task_id),
            )
        return CheckpointMetricsSummary(task_id=task_id)

    def adaptive_checkpoint_policy(
        self,
        task_id: str,
    ) -> CheckpointPolicy:
        summary = self.checkpoint_metrics_summary(task_id)
        if summary.sample_count < self.checkpoint_policy.incremental_min_samples:
            return self.checkpoint_policy
        pressure = max(
            summary.average_size_bytes / max(
                1, self.checkpoint_policy.incremental_size_threshold_bytes),
            summary.average_write_duration_ms / max(
                1.0, self.checkpoint_policy.incremental_write_threshold_ms),
            summary.average_restore_duration_ms / max(
                1.0,
                self.checkpoint_policy.incremental_restore_threshold_ms,
            ),
        )
        if pressure <= 1.0:
            return self.checkpoint_policy
        return replace(
            self.checkpoint_policy,
            minimum_interval_seconds=(
                self.checkpoint_policy.minimum_interval_seconds
                * min(8.0, pressure)
            ),
            maximum_event_interval=max(
                1,
                int(
                    self.checkpoint_policy.maximum_event_interval
                    * min(4.0, pressure)
                ),
            ),
        )

    def incremental_checkpoint_decision(
        self,
        task_id: str,
    ) -> IncrementalCheckpointDecision:
        return decide_incremental_checkpoint(
            self.checkpoint_metrics_summary(task_id),
            self.checkpoint_policy,
        )

    def prune_recovery_bundles(
        self,
        task_id: str,
        policy: CheckpointRetentionPolicy | None = None,
    ) -> CheckpointPruneResult:
        store = self.recovery_bundle_store
        prune = getattr(store, "prune", None)
        if not callable(prune):
            return CheckpointPruneResult(task_id=task_id)
        protected: list[str] = []
        list_for_task = getattr(store, "list_for_task", None)
        references_to = getattr(
            self.object_reference_registry, "references_to", None)
        if callable(list_for_task) and callable(references_to):
            for bundle in list_for_task(task_id):
                bundle_id = getattr(bundle, "bundle_id", "")
                if not bundle_id:
                    continue
                try:
                    refs = references_to(bundle_id, strong_only=True)
                except Exception:
                    refs = ()
                if refs:
                    protected.append(str(bundle_id))
        return cast(
            CheckpointPruneResult,
            prune(
                task_id,
                policy or self.checkpoint_policy.retention,
                protected_ids=tuple(protected),
            ),
        )

    def archive_task_state(self, task_id: str) -> object | None:
        manager = self.state_tier_manager
        archive = getattr(manager, "archive", None)
        load = getattr(self.partition_store, "load", None)
        if not callable(archive) or not callable(load):
            return None
        current = load(task_id)
        if current is None:
            return None
        task, state = current
        pointer = self._state_pointer(task_id)

        def switch_pointer(result: object) -> object | None:
            temperature = getattr(result, "temperature", "")
            temperature_value = getattr(
                temperature, "value", str(temperature))
            return self.update_state_pointer(
                task_id,
                metadata={
                    **(
                        dict(getattr(pointer, "metadata", {}) or {})
                        if pointer is not None else {}
                    ),
                    "storage_temperature": str(temperature_value),
                    "archive_path": str(
                        getattr(result, "archive_path", "") or ""),
                    "archive_digest": str(
                        getattr(result, "digest", "") or ""),
                },
            )

        def delete_hot() -> bool:
            if not state.status.terminal:
                return False
            delete = getattr(self.partition_store, "delete", None)
            if not callable(delete):
                return False
            deleted = bool(delete(
                task_id,
                expected_sequence=state.sequence,
            ))
            if deleted:
                self._states.pop(task_id, None)
                self._task_specs.pop(task_id, None)
                self._handles.pop(task_id, None)
            return deleted

        return cast(object | None, archive(
            task_id,
            terminal=state.status.terminal,
            updated_at=state.updated_at,
            state_payload={
                "task": task_to_mapping(task),
                "state": state_to_mapping(state),
            },
            pointer_payload=(
                pointer.to_dict()
                if hasattr(pointer, "to_dict") else {}),
            pointer_switch=switch_pointer,
            hot_delete=delete_hot,
        ))

    def load_archived_task_state(
        self,
        task_id: str,
    ) -> Mapping[str, object] | None:
        load = getattr(self.state_tier_manager, "load", None)
        return load(task_id) if callable(load) else None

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
            "workspace_generation": state.workspace_generation,
            "workspace_snapshot_id": state.workspace_snapshot_id,
            "artifact_refs": state.artifact_refs,
            "evidence_refs": state.evidence_refs,
            "worker_id": state.worker_id,
            "lease_id": (
                state.lease.lease_id if state.lease is not None else ""),
            "execution_epoch": state.execution_epoch,
            "fence_token": state.fence_token,
            "state_sequence": state.sequence,
            "event_cursor": state.event_cursor.sequence,
            "event_id": state.event_cursor.event_id,
            "event_digest": state.event_cursor.digest,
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

    def _trace_runtime_event(
        self,
        task_id: str,
        event_type: str,
        payload: Mapping[str, object],
    ) -> bool:
        self._flush_progress_before_event(task_id, event_type)
        cursor = self._append_trace(task_id, event_type, payload)
        if cursor is None:
            return False
        if not self._persist(force=event_type.startswith((
            "checkpoint",
            "side_effect",
            "recovery",
            "workspace_state",
            "task_state_transition",
            "task_result",
        ))):
            return False
        self._sync_state_pointer(task_id, cursor)
        return True

    def _commit_state_event(
        self,
        task_id: str,
        payload: Mapping[str, object],
        *,
        event_type: str = "",
        event_id: str = "",
        increment_state_sequence: bool = True,
        publish_notification: bool = True,
    ) -> TaskEventCursor:
        self._flush_progress_before_event(task_id, event_type)
        cursor = self._append_trace(
            task_id,
            event_type,
            payload,
            event_id=event_id,
            increment_state_sequence=increment_state_sequence,
            publish_notification=publish_notification,
        )
        if cursor is None:
            raise RuntimeStateCommitError("event journal append failed")
        defer_or_persist(self, task_id, cursor=cursor)
        return cursor

    def _append_trace(
        self,
        task_id: str,
        event_type: str,
        payload: Mapping[str, object],
        *,
        event_id: str = "",
        increment_state_sequence: bool = False,
        expected_state_sequence: int | None = None,
        resulting_state_sequence: int | None = None,
        publish_notification: bool = True,
    ) -> Optional[TaskEventCursor]:
        state = self._states.get(task_id)
        if state is None:
            return None
        resolved_event_id = str(event_id or uuid.uuid4().hex)
        lookup = getattr(self.events, "cursor_for_event", None)
        if callable(lookup):
            existing = lookup(task_id, resolved_event_id)
            if existing is not None:
                return cast(TaskEventCursor, existing)
        expected_sequence = (
            state.sequence
            if expected_state_sequence is None
            else max(0, int(expected_state_sequence))
        )
        resulting_sequence = (
            expected_sequence + (1 if increment_state_sequence else 0)
            if resulting_state_sequence is None
            else max(0, int(resulting_state_sequence))
        )
        commit = RuntimeStateCommit(
            commit_id=f"commit-{uuid.uuid4().hex[:16]}",
            task_id=task_id,
            expected_state_sequence=expected_sequence,
            resulting_state_sequence=resulting_sequence,
            event_id=resolved_event_id,
            event_sequence=state.event_cursor.sequence + 1,
            state_patch=self._state_projection_patch(
                state,
                expected_sequence=expected_sequence,
                resulting_sequence=resulting_sequence,
            ),
            side_effect_refs=tuple(
                item.effect_id for item in state.side_effects),
        )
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
                    "_runtime_commit": commit.to_dict(),
                    **dict(payload),
                },
                event_type=event_type,
                parent_task_id=state.parent_task_id,
                event_id=resolved_event_id,
            )
        except (OSError, RuntimeError, TypeError, ValueError):
            return None
        resolved_commit = replace(
            commit,
            event_sequence=cursor.sequence,
            event_digest=cursor.digest,
        )
        self._event_commits[task_id] = resolved_commit
        updated_state = replace(
            state,
            event_cursor=cursor,
            sequence=resulting_sequence,
            updated_at=time.time(),
        )
        self._states[task_id] = updated_state
        if publish_notification:
            self._publish_task_notification(updated_state, event_type)
        return cursor

    def _publish_task_notification(
        self,
        state: RuntimeTaskState,
        event_type: str,
    ) -> None:
        sink = self.notification_sink
        if sink is None:
            return
        try:
            sink.publish(TaskStateNotification(
                task_id=state.task_id,
                state_sequence=state.sequence,
                cursor=state.event_cursor,
                status=state.status,
                event_type=event_type,
                wait_kind=state.wait_kind,
                resume_token=state.resume_token,
                worker_id=state.worker_id,
                execution_epoch=state.execution_epoch,
            ))
        except Exception as exc:
            self.last_notification_error = (
                f"{type(exc).__name__}: {exc}")

    def publish_task_state(
        self,
        task_id: str,
        *,
        event_type: str = "task_state_adopted",
    ) -> None:
        self._publish_task_notification(
            self.inspect(task_id),
            event_type,
        )

    def _state_projection_patch(
        self,
        state: RuntimeTaskState,
        *,
        expected_sequence: int,
        resulting_sequence: int,
    ) -> dict[str, object]:
        checkpoint = state.checkpoint
        checkpoint_ref = (
            {
                "checkpoint_id": checkpoint.checkpoint_id,
                "kind": checkpoint.kind,
                "session_id": checkpoint.session_id,
                "turn_id": checkpoint.turn_id,
                "task_id": checkpoint.task_id,
                "digest": checkpoint.digest,
                "path": checkpoint.path,
                "safe_to_resume": checkpoint.safe_to_resume,
                "state_snapshot_id": checkpoint.state_snapshot_id,
                "idempotency_key": checkpoint.idempotency_key,
                "environment_digest": checkpoint.environment_digest,
                "pending_side_effects": list(
                    checkpoint.pending_side_effects),
                "created_at": checkpoint.created_at,
                "metadata": dict(checkpoint.metadata),
            }
            if checkpoint is not None else None
        )
        return {
            "event_cursor": state.event_cursor.sequence + 1,
            "state_sequence_delta": (
                resulting_sequence - expected_sequence),
            "status": state.status.value,
            "wait_condition": (
                {
                    "reason": state.wait_reason,
                    "kind": state.wait_kind,
                    "resume_token": state.resume_token,
                    "waiting_since": state.waiting_since,
                    "resumed_at": state.resumed_at,
                }
                if state.wait_kind or state.wait_reason else None
            ),
            "side_effects": [
                item.to_dict() for item in state.side_effects
            ],
            "continuation_revision": (
                state.continuation.to_dict()
                if state.continuation is not None else None
            ),
            "task_phase": (
                state.phase.to_dict()
                if state.phase is not None else None
            ),
            "workspace_generation": state.workspace_generation,
            "workspace_snapshot_id": state.workspace_snapshot_id,
            "artifact_refs": list(state.artifact_refs),
            "evidence_refs": list(state.evidence_refs),
            "checkpoint_ref": checkpoint_ref,
            "error_info": (
                state.error_info.to_dict()
                if state.error_info is not None else None
            ),
        }

    def _sync_state_pointer(
        self,
        task_id: str,
        cursor: TaskEventCursor,
    ) -> StatePointer | None:
        commit = self._event_commits.get(task_id)
        changes: dict[str, object] = {
            "event_id": cursor.event_id,
            "event_digest": cursor.digest,
        }
        if commit is not None and commit.event_id == cursor.event_id:
            changes["commit_id"] = commit.commit_id
        update = getattr(self, "update_state_pointer", None)
        if not callable(update):
            return None
        try:
            return cast(
                StatePointer | None,
                update(task_id, **changes),
            )
        except Exception:
            return None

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

    def recover_pending_commits(self) -> tuple[str, ...]:
        coordinator = self.commit_coordinator
        if (
            not isinstance(
                coordinator, DurableCrossStoreCommitCoordinator)
            or self.state_pointer_store is None
        ):
            return ()

        def operation(
            record: DurableCommitRecord,
            component: str,
        ) -> Callable[[], object] | None:
            if component != "state_pointer":
                return None
            manifests = getattr(record, "component_manifests", {})
            manifest = (
                manifests.get(component)
                if isinstance(manifests, Mapping) else None)
            task_ids = getattr(record, "task_ids", ())
            task_id = str(
                manifest.get("task_id")
                if isinstance(manifest, Mapping) else ""
                or (task_ids[0] if task_ids else "")
            )
            if not task_id:
                return None
            return lambda: self.update_state_pointer(task_id)

        def owns(record: DurableCommitRecord) -> bool:
            return (
                str(record.metadata.get("commit_kind") or "")
                != "session_changes"
                and "state_pointer" in record.atomic_components
            )

        results = coordinator.recover_pending(
            record_filter=owns,
            atomic_operation_factory=operation,
        )
        self.recovered_commit_ids = tuple(
            str(result.metadata.get("transaction_id") or "")
            for result in results
            if result.metadata.get("transaction_id")
        )
        return self.recovered_commit_ids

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


    def _apply_state_projection_patch(
        self,
        state: RuntimeTaskState,
        commit: RuntimeStateCommit,
        cursor: TaskEventCursor,
    ) -> RuntimeTaskState:
        if commit.state_patch_version != 1:
            raise ValueError(
                f"unsupported state patch version: "
                f"{commit.state_patch_version}")
        patch = commit.state_patch
        patched_status = str(patch.get("status") or "")
        status = (
            RuntimeTaskStatus(patched_status)
            if patched_status else state.status
        )
        if status is not state.status:
            validate_task_status_transition(state.status, status)
        wait_raw = patch.get("wait_condition")
        wait = wait_raw if isinstance(wait_raw, Mapping) else {}
        side_effects_raw = patch.get("side_effects")
        side_effects = (
            tuple(
                TaskSideEffectRecord.from_mapping(item)
                for item in side_effects_raw
                if isinstance(item, Mapping)
            )
            if isinstance(side_effects_raw, list)
            else state.side_effects
        )
        continuation_raw = patch.get("continuation_revision")
        continuation = (
            TaskContinuation.from_mapping(continuation_raw)
            if isinstance(continuation_raw, Mapping)
            else None
            if continuation_raw is None else state.continuation
        )
        phase_raw = patch.get("task_phase")
        phase = (
            TaskPhaseDescriptor.from_dict(phase_raw)
            if isinstance(phase_raw, Mapping)
            else None
            if phase_raw is None else state.phase
        )
        checkpoint_raw = patch.get("checkpoint_ref")
        checkpoint = (
            self._checkpoint_ref_from_mapping(checkpoint_raw)
            if isinstance(checkpoint_raw, Mapping)
            else None
            if checkpoint_raw is None else state.checkpoint
        )
        error_raw = patch.get("error_info")
        error_info = (
            TaskErrorInfo.from_mapping(error_raw)
            if isinstance(error_raw, Mapping)
            else None
            if error_raw is None else state.error_info
        )
        workspace_generation = max(
            state.workspace_generation,
            int(str(patch.get("workspace_generation") or 0)),
        )
        workspace_snapshot_id = (
            str(patch.get("workspace_snapshot_id") or "")
            or state.workspace_snapshot_id
        )
        artifact_refs = self._patch_refs(
            patch.get("artifact_refs"), state.artifact_refs)
        evidence_refs = self._patch_refs(
            patch.get("evidence_refs"), state.evidence_refs)
        return replace(
            state,
            status=status,
            sequence=max(state.sequence, commit.resulting_state_sequence),
            event_cursor=cursor,
            wait_reason=str(wait.get("reason") or ""),
            wait_kind=str(wait.get("kind") or ""),
            resume_token=str(wait.get("resume_token") or ""),
            waiting_since=(
                float(str(wait["waiting_since"]))
                if wait.get("waiting_since") is not None else None
            ),
            resumed_at=(
                float(str(wait["resumed_at"]))
                if wait.get("resumed_at") is not None else None
            ),
            side_effects=side_effects,
            continuation=continuation,
            phase=phase,
            checkpoint=checkpoint,
            error_info=error_info,
            workspace_generation=workspace_generation,
            workspace_snapshot_id=workspace_snapshot_id,
            artifact_refs=artifact_refs,
            evidence_refs=evidence_refs,
            updated_at=max(state.updated_at, cursor.updated_at),
        )

    def _checkpoint_ref_from_mapping(
        self,
        raw: Mapping[str, object],
    ) -> RuntimeCheckpointRef:
        pending = raw.get("pending_side_effects")
        metadata = raw.get("metadata")
        return RuntimeCheckpointRef(
            checkpoint_id=str(raw.get("checkpoint_id") or ""),
            kind=str(raw.get("kind") or "context"),
            session_id=str(raw.get("session_id") or ""),
            turn_id=str(raw.get("turn_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            digest=str(raw.get("digest") or ""),
            path=str(raw.get("path") or ""),
            safe_to_resume=bool(raw.get("safe_to_resume", True)),
            state_snapshot_id=str(raw.get("state_snapshot_id") or ""),
            idempotency_key=str(raw.get("idempotency_key") or ""),
            environment_digest=str(
                raw.get("environment_digest") or ""),
            pending_side_effects=(
                tuple(str(item) for item in pending)
                if isinstance(pending, list) else ()
            ),
            created_at=float(str(raw.get("created_at") or 0.0)),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
        )

    def _patch_refs(
        self,
        raw: object,
        fallback: tuple[str, ...],
    ) -> tuple[str, ...]:
        if not isinstance(raw, list):
            return fallback
        return tuple(dict.fromkeys(
            str(item).strip() for item in raw if str(item).strip()))

    def _state_pointer(self, task_id: str) -> object | None:
        store = self.state_pointer_store
        get = getattr(store, "get", None)
        return get(task_id) if callable(get) else None

    def _pointer_reconciliation_error(
        self,
        task_id: str,
        state: RuntimeTaskState,
        pointer: object | None,
    ) -> str:
        if pointer is None:
            return ""
        pointer_state_sequence = int(
            getattr(pointer, "state_sequence", 0) or 0)
        if pointer_state_sequence > state.sequence:
            return (
                "StatePointer is ahead of task state: "
                f"{pointer_state_sequence} > {state.sequence}"
            )
        pointer_cursor = TaskEventCursor(
            sequence=int(getattr(pointer, "event_cursor", 0) or 0),
            event_id=str(getattr(pointer, "event_id", "") or ""),
            digest=str(getattr(pointer, "event_digest", "") or ""),
        )
        if pointer_cursor.sequence <= 0:
            return ""
        verified = self.events.verify(
            task_id,
            expected_cursor=pointer_cursor,
        )
        if not verified.valid:
            return (
                "StatePointer event mismatch: "
                f"{verified.error_code}: {verified.reason}"
            )
        return ""

    def _quarantine_loaded_state(
        self,
        state: RuntimeTaskState,
        code: str,
        reason: str,
    ) -> RuntimeTaskState:
        info = TaskErrorInfo(
            category=TaskErrorClass.STORAGE,
            retryable=False,
            message=f"{code}: {reason}",
            details={"error_code": code},
        )
        return replace(
            state,
            status=RuntimeTaskStatus.WAITING_STORAGE,
            lease=None,
            error=info.message,
            error_info=info,
            sequence=state.sequence + 1,
            updated_at=time.time(),
        )

    def _persist(self, *, force: bool = False) -> bool:
        self.last_persist_durable = True
        if self.partition_store is not None:
            return self._persist_partitioned(force=force)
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
        return True

    def _persist_partitioned(self, *, force: bool = False) -> bool:
        store = self.partition_store
        commit = getattr(store, "commit", None)
        if not callable(commit):
            self.last_persist_error = (
                "partition store lacks commit operation")
            return False
        changed = [
            task_id for task_id, state in self._states.items()
            if self._persisted_sequences.get(task_id, 0) != state.sequence
            or task_id not in self._persisted_sequences
        ]
        operations: list[TaskCommitOperation] = []
        error = ""
        for task_id in changed:
            task = self._task_specs.get(task_id)
            state = self._states[task_id]
            if task is None:
                error = f"runtime task spec 缺失: {task_id}"
                break
            operations.append(TaskCommitOperation(
                task_id=task_id,
                expected_sequence=self._persisted_sequences.get(
                    task_id, 0),
                operation=partial(
                    self._commit_partition_task,
                    task_id,
                    task,
                    state,
                    commit,
                ),
            ))
        if self.commit_queue is None:
            error = "partition commit queue unavailable"
        else:
            try:
                result = self.commit_queue.submit(
                    operations,
                    profile=self.durability_profile,
                    force=force,
                )
                if result.skipped:
                    self.last_persist_durable = False
                    self.last_persist_error = ""
                    self._refresh_storage_pressure()
                    return True
                if result.errors:
                    error = result.errors[0]
                committed = list(result.committed_tasks)
            except TaskCommitQueueFull as exc:
                error = f"state_commit_queue_full: {exc}"
                committed = []
        self.last_persist_error = error
        self._refresh_storage_pressure()
        if not error:
            for task_id in committed:
                self._persisted_sequences[task_id] = (
                    self._states[task_id].sequence)
            return True
        self._handle_persist_failure(error)
        return False

    def _commit_partition_task(
        self,
        task_id: str,
        task: RuntimeTask,
        state: RuntimeTaskState,
        commit: object,
    ) -> str:
        operation = cast(Any, commit)
        return str(operation(
            task_id=task_id,
            expected_sequence=self._persisted_sequences.get(task_id, 0),
            task=task,
            state=state,
            execution_epoch=state.execution_epoch,
            fence_token=state.fence_token,
            owner=self.owner,
            fence_validator=self._validate_state_commit,
        ) or "")

    def _refresh_storage_pressure(self) -> None:
        queue_stats = (
            self.commit_queue.stats()
            if self.commit_queue is not None else {})
        event_stats: dict[str, float] = {}
        stats = getattr(self.events, "stats", None)
        if callable(stats):
            event_stats = {
                str(key): float(value)
                for key, value in stats().items()
            }
        pressure = max(
            float(queue_stats.get("saturation", 0.0)),
            min(
                1.0,
                float(queue_stats.get("commit_p95_ms", 0.0)) / 250.0,
            ),
            min(
                1.0,
                float(event_stats.get("append_p95_ms", 0.0)) / 100.0,
            ),
            1.0 if queue_stats.get("queue_rejections", 0) else 0.0,
        )
        self.capacity.update_storage_pressure(pressure)

    def _handle_persist_failure(self, error: str) -> None:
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


# re-exported from .task_runtime_support (public surface preserved)
from .task_runtime_support import (
    _capability_grant_for_task as _capability_grant_for_task,
    _wait_resume_budget_check as _wait_resume_budget_check,
)



__all__ = ["LocalRuntimeTaskHandle", "LocalTaskRuntime", "RUNTIME_TASK_STATE_VERSION", "RuntimeTaskTimeout"]
