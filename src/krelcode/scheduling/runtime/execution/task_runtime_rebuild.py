"""Schedulable rebuild, bundle capture and loaded-state reconciliation."""

# mypy: disable-error-code="arg-type,attr-defined,no-any-return,has-type,override,misc,var-annotated"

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
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.checkpoint import CheckpointMetrics, CheckpointTrigger
from krelcode.contracts.execution_fence import FenceConflictError
from krelcode.contracts.task_lifecycle import RuntimeStateCommit, TaskEventCursor, TaskRecoveryCheck
from krelcode.contracts.side_effects import SideEffectStatus
from krelcode.contracts.side_effects_derivation import evaluate_side_effect_replay
from .task_state_store import RuntimeStateStoreCorrupted, load_runtime_task_records, state_to_mapping, task_to_mapping
from .task_rebuild import TaskRebuildAction, TaskSchedulableRebuildResult, TaskSchedulingRebuildPolicy
from krelcode.contracts.task_errors import RuntimeTaskRecoveryBlocked
from .task_handle import LocalRuntimeTaskHandle


class TaskRebuildMixin:
            async def rebuild_schedulable_tasks(
                self,
                executors: Mapping[str, RuntimeTaskExecutorPort],
                *,
                policy: TaskSchedulingRebuildPolicy | None = None,
            ) -> tuple[TaskSchedulableRebuildResult, ...]:
                """Rebuild dispatch only from durable, verified task facts."""
                resolved = policy or TaskSchedulingRebuildPolicy()
                results: list[TaskSchedulableRebuildResult] = []
                for task_id in sorted(self._task_specs):
                    task = self._task_specs.get(task_id)
                    state = self._states.get(task_id)
                    if task is None or state is None:
                        results.append(TaskSchedulableRebuildResult(
                            task_id,
                            TaskRebuildAction.BLOCKED,
                            reason="task state missing during scheduler rebuild",
                        ))
                        continue
                    if state.status is not RuntimeTaskStatus.INTERRUPTED:
                        results.append(TaskSchedulableRebuildResult(
                            task_id,
                            TaskRebuildAction.SKIPPED,
                            reason=f"state is not rebuildable: {state.status.value}",
                        ))
                        continue
                    existing = self._tasks.get(task_id)
                    if existing is not None and not existing.done():
                        results.append(TaskSchedulableRebuildResult(
                            task_id,
                            TaskRebuildAction.SKIPPED,
                            reason="task is already scheduled",
                        ))
                        continue
                    checks: list[TaskRecoveryCheck] = []
                    business_ok = bool(task.business_task_id)
                    checks.append(TaskRecoveryCheck(
                        code="scheduler.business_task",
                        passed=business_ok or not resolved.require_business_task,
                        reason=(
                            "" if business_ok or not resolved.require_business_task
                            else "business task id is missing"
                        ),
                        evidence={"business_task_id": task.business_task_id},
                    ))
                    restart_ok = bool(task.resume_on_restart)
                    checks.append(TaskRecoveryCheck(
                        code="scheduler.restart_opt_in",
                        passed=restart_ok or not resolved.require_restart_opt_in,
                        reason=(
                            ""
                            if restart_ok or not resolved.require_restart_opt_in
                            else "task did not opt in to automatic restart"
                        ),
                        evidence={"resume_on_restart": task.resume_on_restart},
                    ))
                    checkpoint_ok = bool(
                        state.checkpoint is not None
                        and state.checkpoint.task_id == task_id
                    )
                    checks.append(TaskRecoveryCheck(
                        code="scheduler.checkpoint",
                        passed=checkpoint_ok or not resolved.require_checkpoint,
                        reason=(
                            "" if checkpoint_ok or not resolved.require_checkpoint
                            else "task has no matching recovery checkpoint"
                        ),
                        evidence={
                            "checkpoint_id": (
                                state.checkpoint.checkpoint_id
                                if state.checkpoint is not None else ""),
                        },
                    ))
                    fence_check = TaskRecoveryCheck(
                        code="scheduler.fence_reacquire",
                        passed=(
                            self.fence_store is None
                            or state.execution_epoch > 0
                        ),
                        reason=(
                            ""
                            if self.fence_store is None or state.execution_epoch > 0
                            else "durable task has no execution epoch to hand off"
                        ),
                        evidence={
                            "execution_epoch": state.execution_epoch,
                            "action": "acquire_new_recovery_fence",
                        },
                    )
                    checks.append(fence_check)
                    replay = evaluate_side_effect_replay(state.side_effects)
                    unresolved_effects = tuple(
                        effect for effect in state.side_effects
                        if SideEffectStatus(effect.status) not in {
                            SideEffectStatus.NOT_APPLIED,
                            SideEffectStatus.COMPENSATED,
                        }
                    )
                    queryable = bool(
                        replay.allowed
                        or (
                            self.authoritative_query is not None
                            and unresolved_effects
                            and all(
                                effect.external_object_id
                                and effect.authoritative_query
                                for effect in unresolved_effects
                            )
                        )
                    )
                    checks.append(TaskRecoveryCheck(
                        code="scheduler.side_effects",
                        passed=(
                            queryable
                            or not resolved.require_authoritative_side_effect_query
                        ),
                        reason=(
                            ""
                            if queryable
                            or not resolved.require_authoritative_side_effect_query
                            else replay.reason or "side effects cannot be reconciled"
                        ),
                        evidence={
                            "effect_ids": [
                                effect.effect_id for effect in unresolved_effects
                            ],
                        },
                    ))
                    executor = executors.get(task_id)
                    checks.append(TaskRecoveryCheck(
                        code="scheduler.executor",
                        passed=executor is not None,
                        reason="" if executor is not None else "executor is missing",
                    ))
                    blocked = next(
                        (item for item in checks if not item.passed), None)
                    if blocked is not None or executor is None:
                        results.append(TaskSchedulableRebuildResult(
                            task_id,
                            TaskRebuildAction.BLOCKED,
                            reason=(
                                blocked.reason if blocked is not None
                                else "executor is missing"),
                            checks=tuple(checks),
                        ))
                        continue
                    try:
                        await self.recover(task_id, executor)
                    except RuntimeTaskRecoveryBlocked as exc:
                        results.append(TaskSchedulableRebuildResult(
                            task_id,
                            TaskRebuildAction.BLOCKED,
                            reason=exc.decision.checks[0].reason
                            if exc.decision.checks else "recovery blocked",
                            checks=tuple((*checks, *exc.decision.checks)),
                        ))
                    except FenceConflictError as exc:
                        results.append(TaskSchedulableRebuildResult(
                            task_id,
                            TaskRebuildAction.BLOCKED,
                            reason=str(exc),
                            checks=tuple(checks),
                        ))
                    else:
                        rebuilt_state = self.inspect(task_id)
                        results.append(TaskSchedulableRebuildResult(
                            task_id,
                            (
                                TaskRebuildAction.WAITING
                                if rebuilt_state.status is RuntimeTaskStatus.WAITING
                                else TaskRebuildAction.SCHEDULED
                            ),
                            reason=(
                                "pending wait gate restored task to WAITING"
                                if rebuilt_state.status is RuntimeTaskStatus.WAITING
                                else "recovery preflight passed"
                            ),
                            checks=tuple(checks),
                        ))
                return tuple(results)


            def capture_recovery_bundle(
                self,
                checkpoint: RuntimeCheckpointRef,
                state: RuntimeTaskState,
            ) -> RuntimeCheckpointRef:
                store = self.recovery_bundle_store
                record = getattr(store, "record", None)
                if not callable(record):
                    return checkpoint
                started = time.perf_counter()
                task = self._task_specs.get(state.task_id)
                child_tasks = tuple(
                    {
                        "task": task_to_mapping(self._task_specs[item.task_id]),
                        "state": state_to_mapping(item),
                    }
                    for item in self._states.values()
                    if (
                        item.parent_task_id == state.task_id
                        and item.task_id in self._task_specs
                    )
                )
                wait_records: tuple[Mapping[str, object], ...] = ()
                find_pending = getattr(self.wait_store, "find_pending", None)
                if callable(find_pending):
                    try:
                        wait_records = tuple(
                            item.to_dict()
                            for item in find_pending(task_id=state.task_id)
                        )
                    except Exception:
                        wait_records = ()
                previous_bundle = None
                latest_for_task = getattr(store, "latest_for_task", None)
                if callable(latest_for_task):
                    try:
                        previous_bundle = latest_for_task(state.task_id)
                    except Exception:
                        previous_bundle = None
                bundle = TaskRecoveryBundle(
                    bundle_id=f"bundle-{uuid.uuid4().hex[:16]}",
                    task_id=state.task_id,
                    checkpoint_id=checkpoint.checkpoint_id,
                    state_sequence=state.sequence,
                    event_cursor=state.event_cursor,
                    task_status=state.status,
                    continuation=state.continuation,
                    side_effect_statuses=tuple(
                        {
                            "effect_id": item.effect_id,
                            "status": SideEffectStatus(item.status).value,
                            "external_system": item.external_system,
                            "external_object_id": item.external_object_id,
                            "external_object_type": item.external_object_type,
                        }
                        for item in state.side_effects
                    ),
                    workspace_generation=int(str(
                        checkpoint.metadata.get("workspace_generation")
                        or state.workspace_generation or 0)),
                    workspace_snapshot_id=str(
                        checkpoint.metadata.get("workspace_snapshot_id")
                        or state.workspace_snapshot_id or ""),
                    environment_digest=state.environment_digest,
                    recovery_policy_version=str(
                        checkpoint.metadata.get("recovery_policy_version") or "1"),
                    state_payload=state_to_mapping(state),
                    task_spec_payload=(
                        task_to_mapping(task) if task is not None else {}),
                    child_tasks=child_tasks,
                    wait_records=wait_records,
                )
                stored = cast(TaskRecoveryBundle, record(bundle))
                duration_ms = (time.perf_counter() - started) * 1000.0
                metrics_store = self.checkpoint_metrics_store
                record_metrics = getattr(metrics_store, "record", None)
                if callable(record_metrics):
                    lag_events = max(
                        0,
                        state.event_cursor.sequence - (
                            previous_bundle.event_cursor.sequence
                            if previous_bundle is not None else 0),
                    )
                    lag_seconds = max(
                        0.0,
                        time.time() - (
                            previous_bundle.created_at
                            if previous_bundle is not None else 0.0),
                    )
                    unknown_side_effects = sum(
                        1 for item in state.side_effects
                        if SideEffectStatus(item.status) in {
                            SideEffectStatus.PENDING,
                            SideEffectStatus.UNKNOWN,
                            SideEffectStatus.COMPENSATION_FAILED,
                        }
                    )
                    objective = self.checkpoint_policy.objective.evaluate(
                        state_lag_seconds=0.0,
                        context_lag_seconds=lag_seconds,
                        workspace_lag_seconds=(
                            0.0
                            if str(checkpoint.metadata.get(
                                "checkpoint_trigger") or "")
                            == CheckpointTrigger.WORKSPACE_CHANGE.value
                            else lag_seconds
                        ),
                        checkpoint_lag_events=lag_events,
                        unknown_side_effects=unknown_side_effects,
                    )
                    size_bytes = len(json.dumps(
                        stored.to_dict(),
                        ensure_ascii=False,
                        sort_keys=True,
                        default=str,
                    ).encode("utf-8"))
                    record_metrics(CheckpointMetrics(
                        task_id=state.task_id,
                        checkpoint_id=checkpoint.checkpoint_id,
                        bundle_id=stored.bundle_id,
                        trigger=str(
                            checkpoint.metadata.get("checkpoint_trigger") or "manual"),
                        size_bytes=size_bytes,
                        write_duration_ms=duration_ms,
                        lag_events=lag_events,
                        lag_seconds=lag_seconds,
                        state_sequence=state.sequence,
                        context_rpo_seconds=lag_seconds,
                        workspace_rpo_seconds=objective.workspace_lag_seconds,
                        objective_passed=objective.passed,
                        metadata={
                            "objective": objective.to_dict(),
                            "child_task_count": len(child_tasks),
                            "wait_record_count": len(wait_records),
                        },
                    ))
                add_reference = getattr(
                    self.object_reference_registry, "add", None)
                if callable(add_reference):
                    try:
                        from krelcode.contracts.state_pointers import ObjectReference
                        add_reference(ObjectReference(
                            reference_id="",
                            source_object_id=state.task_id,
                            target_object_id=stored.bundle_id,
                            reference_type="task_recovery_bundle",
                            strong=False,
                            created_by_task=state.task_id,
                        ))
                        if stored.workspace_snapshot_id:
                            add_reference(ObjectReference(
                                reference_id="",
                                source_object_id=stored.bundle_id,
                                target_object_id=stored.workspace_snapshot_id,
                                reference_type="recovery_bundle_snapshot",
                                strong=True,
                                created_by_task=state.task_id,
                            ))
                    except Exception:
                        pass
                return replace(
                    checkpoint,
                    metadata={
                        **dict(checkpoint.metadata),
                        "recovery_bundle_id": stored.bundle_id,
                        "recovery_bundle_digest": stored.digest,
                    },
                )


            def _reconcile_loaded_event_state(
                self,
                task_id: str,
                state: RuntimeTaskState,
            ) -> RuntimeTaskState:
                integrity = self.events.verify(
                    task_id,
                    expected_cursor=state.event_cursor,
                )
                if not integrity.valid:
                    self.last_load_error = integrity.reason
                    return self._quarantine_loaded_state(
                        state,
                        integrity.error_code,
                        integrity.reason,
                    )
                trailing = self.events.read(
                    task_id,
                    after_sequence=state.event_cursor.sequence,
                    limit=100_000,
                )
                projected = state
                for record in trailing:
                    cursor = TaskEventCursor(
                        sequence=int(str(record.get("sequence") or 0)),
                        event_id=str(record.get("event_id") or ""),
                        digest=str(record.get("digest") or ""),
                        updated_at=float(str(record.get("timestamp") or 0.0)),
                    )
                    payload = record.get("payload")
                    commit_raw = (
                        payload.get("_runtime_commit")
                        if isinstance(payload, Mapping) else None
                    )
                    if isinstance(commit_raw, Mapping):
                        try:
                            commit = RuntimeStateCommit.from_mapping(commit_raw)
                        except (TypeError, ValueError) as exc:
                            return self._quarantine_loaded_state(
                                projected,
                                "runtime_state_commit_invalid",
                                f"runtime commit invalid: {exc}",
                            )
                        if commit.task_id != task_id:
                            return self._quarantine_loaded_state(
                                projected,
                                "runtime_state_commit_task_mismatch",
                                "runtime commit task does not match journal event",
                            )
                        if commit.expected_state_sequence > projected.sequence:
                            return self._quarantine_loaded_state(
                                projected,
                                "runtime_state_projection_gap",
                                (
                                    "event projection expected state sequence "
                                    f"{commit.expected_state_sequence}, current "
                                    f"{projected.sequence}"
                                ),
                            )
                        try:
                            projected = self._apply_state_projection_patch(
                                projected,
                                commit,
                                cursor,
                            )
                        except (TypeError, ValueError) as exc:
                            return self._quarantine_loaded_state(
                                projected,
                                "runtime_state_projection_invalid",
                                str(exc),
                            )
                    else:
                        projected = replace(
                            projected,
                            sequence=max(
                                projected.sequence, cursor.sequence),
                            event_cursor=cursor,
                        updated_at=max(
                            projected.updated_at, cursor.updated_at),
                    )
                if not trailing:
                    # 没有待回放事件时，开头那次 verify 已校验过同一游标；
                    # 再跑一遍会对整份任务日志重复做 JSON 规范化 + SHA256。
                    return projected
                verified = self.events.verify(
                    task_id,
                    expected_cursor=projected.event_cursor,
                )
                if not verified.valid:
                    return self._quarantine_loaded_state(
                        projected,
                        verified.error_code,
                        verified.reason,
                    )
                return projected


            def _load(self) -> None:
                if self.partition_store is None and self.state_path is None:
                    return
                try:
                    if self.partition_store is not None:
                        load_all = getattr(self.partition_store, "load_all", None)
                        if not callable(load_all):
                            raise RuntimeStateStoreCorrupted(
                                "partition store lacks load_all")
                        tasks, loaded_states, next_id = load_all()
                        if not tasks and self.state_path is not None:
                            import_legacy = getattr(
                                self.partition_store, "import_legacy", None)
                            if callable(import_legacy):
                                imported = int(import_legacy(self.state_path) or 0)
                                if imported:
                                    tasks, loaded_states, next_id = load_all()
                    else:
                        tasks, loaded_states, next_id = load_runtime_task_records(
                            cast(Path, self.state_path))
                except RuntimeStateStoreCorrupted as exc:
                    self.last_load_error = str(exc)
                    raise
                recovered: list[str] = []
                needs_persist: set[str] = set()
                for task_id, task in tasks.items():
                    state = loaded_states[task_id]
                    auto_transition_previous: RuntimeTaskState | None = None
                    persisted_sequence = state.sequence
                    original_cursor = state.event_cursor
                    original_sequence = state.sequence
                    reconciled = self._reconcile_loaded_event_state(task_id, state)
                    state = reconciled
                    if (
                        state.sequence != original_sequence
                        or state.event_cursor != original_cursor
                    ):
                        needs_persist.add(task_id)
                    if state.status is RuntimeTaskStatus.WAITING_STORAGE:
                        recovered.append(task_id)
                        needs_persist.add(task_id)
                    else:
                        pointer = self._state_pointer(task_id)
                        pointer_error = self._pointer_reconciliation_error(
                            task_id, state, pointer)
                        if pointer_error:
                            state = self._quarantine_loaded_state(
                                state,
                                "state_pointer_mismatch",
                                pointer_error,
                            )
                            recovered.append(task_id)
                            needs_persist.add(task_id)
                    if state.status is RuntimeTaskStatus.PAUSED:
                        state = replace(state, lease=None)
                    elif state.status is RuntimeTaskStatus.WAITING_STORAGE:
                        state = replace(state, lease=None)
                    elif not state.status.terminal:
                        auto_transition_previous = state
                        state = replace(
                            state,
                            status=RuntimeTaskStatus.INTERRUPTED,
                            lease=None,
                            sequence=state.sequence + 1,
                            error="runtime restarted before task completed",
                            updated_at=time.time(),
                        )
                        recovered.append(task_id)
                        needs_persist.add(task_id)
                    self._task_specs[task_id] = task
                    self._states[task_id] = state
                    self._persisted_sequences[task_id] = persisted_sequence
                    if auto_transition_previous is not None:
                        cursor = self._record_direct_transition(
                            auto_transition_previous,
                            state,
                            reason="runtime restarted before task completed",
                        )
                        if cursor is not None:
                            state = self.inspect(task_id)
                    if (
                        self.state_pointer_store is not None
                        and state.status is not RuntimeTaskStatus.WAITING_STORAGE
                    ):
                        pointer = self._state_pointer(task_id)
                        if (
                            pointer is None
                            or int(getattr(pointer, "state_sequence", 0) or 0)
                            < state.sequence
                            or int(getattr(pointer, "event_cursor", 0) or 0)
                            < state.event_cursor.sequence
                        ):
                            self.update_state_pointer(task_id)
                    if task.idempotency_key:
                        self._idempotency[task.idempotency_key] = task_id
                    self._handles[task_id] = LocalRuntimeTaskHandle(
                        self, task_id, state.turn_id)
                self._counter = count(next_id)
                self.recovered_task_ids = tuple(sorted(recovered))
                if needs_persist:
                    self._persist(force=True)
