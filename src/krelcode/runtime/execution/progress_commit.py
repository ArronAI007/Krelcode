"""Coalesce only explicitly lossy progress before durable Task commits."""

from __future__ import annotations

import time
from dataclasses import dataclass
from threading import RLock
from typing import Callable, Mapping

ProgressSink = Callable[[str, Mapping[str, object], str], object]
Clock = Callable[[], float]


@dataclass(frozen=True)
class PendingProgress:
    task_id: str
    event_type: str
    key: str
    payload: Mapping[str, object]
    updated_at: float


class DurableProgressCoalescer:
    """Delay safe progress writes and flush them before critical commits."""

    DEFAULT_EVENT_TYPES = frozenset({
        "task_progress",
        "tool_progress",
        "stream_progress",
        "ToolProgress",
    })

    def __init__(
        self,
        sink: ProgressSink,
        *,
        delay_seconds: float = 1.0,
        batch_size: int = 8,
        allowed_event_types: frozenset[str] = DEFAULT_EVENT_TYPES,
        clock: Clock = time.time,
    ) -> None:
        self.sink = sink
        self.delay_seconds = max(0.0, float(delay_seconds))
        self.batch_size = max(1, int(batch_size))
        self.allowed_event_types = frozenset(
            str(item).strip()
            for item in allowed_event_types
            if str(item).strip()
        )
        self.clock = clock
        self._pending: dict[
            tuple[str, str, str], PendingProgress
        ] = {}
        self._last_flush: dict[str, float] = {}
        self._flushing = False
        self._lock = RLock()

    def offer(
        self,
        task_id: str,
        payload: Mapping[str, object],
        *,
        event_type: str = "task_progress",
        key: str = "",
    ) -> int:
        resolved_task = str(task_id or "").strip()
        resolved_type = str(event_type or "task_progress").strip()
        if not resolved_task:
            raise ValueError("progress task_id 不能为空")
        self._require_lossy_type(resolved_type)
        resolved_key = str(key or resolved_type).strip()
        now = self.clock()
        with self._lock:
            self._pending[(
                resolved_task, resolved_type, resolved_key
            )] = PendingProgress(
                task_id=resolved_task,
                event_type=resolved_type,
                key=resolved_key,
                payload=dict(payload),
                updated_at=now,
            )
            task_count = sum(
                1 for item in self._pending.values()
                if item.task_id == resolved_task
            )
            last_flush = self._last_flush.setdefault(
                resolved_task, now)
            due = (
                task_count >= self.batch_size
                or now - last_flush >= self.delay_seconds
            )
        return self.flush(resolved_task) if due else 0

    def flush_before(
        self,
        task_id: str,
        event_type: str,
    ) -> int:
        if (
            event_type in self.allowed_event_types
            or self._flushing
        ):
            return 0
        return self.flush(task_id)

    def flush(self, task_id: str = "") -> int:
        with self._lock:
            if self._flushing:
                return 0
            keys = [
                key for key, item in self._pending.items()
                if not task_id or item.task_id == task_id
            ]
            if not keys:
                return 0
            values = [self._pending.pop(key) for key in keys]
            self._flushing = True
        delivered = 0
        try:
            for index, item in enumerate(values):
                try:
                    self.sink(
                        item.task_id,
                        {
                            **dict(item.payload),
                            "progress_key": item.key,
                            "progress_coalesced": True,
                        },
                        item.event_type,
                    )
                except Exception:
                    with self._lock:
                        for pending in values[index:]:
                            self._pending[(
                                pending.task_id,
                                pending.event_type,
                                pending.key,
                            )] = pending
                    raise
                delivered += 1
                with self._lock:
                    self._last_flush[item.task_id] = self.clock()
        finally:
            with self._lock:
                self._flushing = False
        return delivered

    def pending(self, task_id: str = "") -> tuple[PendingProgress, ...]:
        with self._lock:
            return tuple(sorted(
                (
                    item for item in self._pending.values()
                    if not task_id or item.task_id == task_id
                ),
                key=lambda item: (item.task_id, item.updated_at, item.key),
            ))

    def _require_lossy_type(self, event_type: str) -> None:
        if event_type not in self.allowed_event_types:
            raise ValueError(
                f"{event_type} 不是允许延迟的 progress event")


__all__ = [
    "DurableProgressCoalescer",
    "PendingProgress",
    "ProgressSink",
]
