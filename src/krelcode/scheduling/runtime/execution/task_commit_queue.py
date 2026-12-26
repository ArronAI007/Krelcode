"""Bounded ordered state commits for partitioned task storage."""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Callable, Sequence

from krelcode.contracts.runtime_task import DurabilityProfile


@dataclass(frozen=True)
class TaskCommitOperation:
    task_id: str
    expected_sequence: int
    operation: Callable[[], str]


@dataclass(frozen=True)
class TaskCommitQueueResult:
    errors: tuple[str, ...] = ()
    committed_tasks: tuple[str, ...] = ()
    skipped: bool = False


class TaskCommitQueueFull(RuntimeError):
    pass


class LocalTaskCommitQueue:
    def __init__(
        self,
        *,
        max_pending: int = 128,
        max_workers: int = 4,
    ) -> None:
        self.max_pending = max(1, int(max_pending))
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, int(max_workers)),
            thread_name_prefix="krelcode-state-commit",
        )
        self._task_locks: dict[str, threading.Lock] = {}
        self._lock = threading.RLock()
        self._pending = 0
        self._latencies_ms: list[float] = []
        self._queue_rejections = 0
        self._coalesced = 0
        self.closed = False

    def submit(
        self,
        operations: Sequence[TaskCommitOperation],
        *,
        profile: DurabilityProfile | str,
        force: bool = False,
    ) -> TaskCommitQueueResult:
        resolved = DurabilityProfile(profile)
        if resolved is DurabilityProfile.EPHEMERAL and not force:
            return TaskCommitQueueResult(skipped=True)
        selected = self._coalesce(operations, resolved)
        with self._lock:
            if self._pending + len(selected) > self.max_pending:
                self._queue_rejections += 1
                raise TaskCommitQueueFull(
                    "state commit queue capacity exhausted")
            self._pending += len(selected)
        futures: dict[Future[str], TaskCommitOperation] = {}
        for operation in selected:
            futures[self._executor.submit(
                self._run_operation,
                operation,
            )] = operation
        wait(tuple(futures), timeout=None)
        errors: list[str] = []
        committed: list[str] = []
        for future, operation in futures.items():
            try:
                error = future.result()
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
            if error:
                errors.append(error)
            else:
                committed.append(operation.task_id)
        return TaskCommitQueueResult(
            errors=tuple(errors),
            committed_tasks=tuple(committed),
        )

    def flush(self) -> None:
        """Wait for current executor work before shutdown."""
        self._executor.shutdown(wait=True)
        self.closed = True

    def stats(self) -> dict[str, float]:
        with self._lock:
            samples = sorted(self._latencies_ms[-1_000:])
            p95 = (
                samples[min(len(samples) - 1, int((len(samples) - 1) * .95))]
                if samples else 0.0
            )
            return {
                "pending": float(self._pending),
                "max_pending": float(self.max_pending),
                "saturation": self._pending / self.max_pending,
                "commit_p95_ms": p95,
                "queue_rejections": float(self._queue_rejections),
                "coalesced": float(self._coalesced),
            }

    def _coalesce(
        self,
        operations: Sequence[TaskCommitOperation],
        profile: DurabilityProfile,
    ) -> tuple[TaskCommitOperation, ...]:
        if profile is DurabilityProfile.STRICT:
            return tuple(operations)
        selected: list[TaskCommitOperation] = []
        indexes: dict[tuple[str, int], int] = {}
        for operation in operations:
            key = (operation.task_id, operation.expected_sequence)
            previous_index = indexes.get(key)
            if previous_index is not None:
                selected[previous_index] = operation
                with self._lock:
                    self._coalesced += 1
            else:
                indexes[key] = len(selected)
                selected.append(operation)
        return tuple(selected)

    def _run_operation(self, operation: TaskCommitOperation) -> str:
        started = time.perf_counter()
        lock = self._task_lock(operation.task_id)
        try:
            with lock:
                return operation.operation()
        finally:
            latency = (time.perf_counter() - started) * 1000.0
            with self._lock:
                self._pending = max(0, self._pending - 1)
                self._latencies_ms.append(latency)
                if len(self._latencies_ms) > 2_000:
                    del self._latencies_ms[:-2_000]

    def _task_lock(self, task_id: str) -> threading.Lock:
        with self._lock:
            return self._task_locks.setdefault(
                task_id, threading.Lock())


__all__ = [
    "LocalTaskCommitQueue",
    "TaskCommitOperation",
    "TaskCommitQueueFull",
    "TaskCommitQueueResult",
]
