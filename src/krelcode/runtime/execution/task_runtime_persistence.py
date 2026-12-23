"""Persistence and state-pointer codec for LocalTaskRuntime."""

# mypy: disable-error-code="attr-defined,no-any-return"

from __future__ import annotations

import time
import uuid
from dataclasses import replace
from functools import partial
from typing import Any, Mapping, Optional, cast

from krelcode.contracts.runtime_state import (
    RuntimeCheckpointRef,
    RuntimeTaskState,
    RuntimeTaskStatus,
    TaskEventCursor,
    validate_task_status_transition,
)
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.task_errors import RuntimeStateCommitError
from krelcode.contracts.task_notifications import TaskStateNotification
from krelcode.contracts.task_lifecycle import (
    RuntimeStateCommit,
    TaskContinuation,
    TaskErrorClass,
    TaskErrorInfo,
)
from krelcode.contracts.side_effects import TaskSideEffectRecord
from krelcode.contracts.state_objects import StatePointer
from krelcode.contracts.task_phase import TaskPhaseDescriptor
from .task_event_commit import defer_or_persist

from .task_commit_queue import TaskCommitOperation, TaskCommitQueueFull
from .task_state_store import commit_runtime_task_payload


class TaskPersistenceMixin:
    """Durable task commits owned by ``LocalTaskRuntime``."""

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



__all__ = ["TaskPersistenceMixin"]
