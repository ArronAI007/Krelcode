"""Persistence and state-pointer codec for LocalTaskRuntime."""

# mypy: disable-error-code="attr-defined,no-any-return"

from __future__ import annotations

import time
from dataclasses import replace
from functools import partial
from typing import Any, Mapping, cast

from krelcode.contracts.runtime_state import (
    RuntimeCheckpointRef,
    RuntimeTaskState,
    RuntimeTaskStatus,
    TaskEventCursor,
)
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.task_lifecycle import TaskErrorClass, TaskErrorInfo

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


__all__ = ["TaskPersistenceMixin"]
