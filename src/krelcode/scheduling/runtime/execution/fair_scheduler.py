"""Priority-aware fair scheduling for local runtime task execution."""

from __future__ import annotations

import asyncio
import itertools
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Mapping, Optional

from krelcode.contracts.attribution import UsageAttribution
from krelcode.contracts.capacity import CapacityClass, TaskSchedulingClass
from krelcode.contracts.concurrency import FairnessMetrics
from krelcode.contracts.runtime_task import TaskPriority


@dataclass(frozen=True)
class ClassLimits:
    """Per-class active limits and optional total ceiling."""

    per_class: Mapping[CapacityClass, int] = field(default_factory=dict)
    total: Optional[int] = None

    def limit_for(self, capacity_class: CapacityClass) -> Optional[int]:
        resolved = CapacityClass(capacity_class)
        for key, value in self.per_class.items():
            if CapacityClass(key) is resolved:
                return max(0, int(value))
        return None


@dataclass
class _Waiter:
    task_id: str
    scheduling_class: TaskSchedulingClass
    sequence: int
    future: asyncio.Future[None]
    attribution: UsageAttribution
    queued_at: float
    priority: TaskPriority
    capacity_class: CapacityClass = CapacityClass.USER_TASK


class LocalFairTaskScheduler:
    def __init__(
        self,
        *,
        max_active: int,
        background_reserved_slots: int = 1,
        priority_aging_interval_seconds: float = 30.0,
        max_priority_boost: int = 3,
        class_limits: Optional[ClassLimits] = None,
    ) -> None:
        self.max_active = max(1, int(max_active))
        self.background_reserved_slots = min(
            self.max_active - 1,
            max(0, int(background_reserved_slots)),
        )
        self._active = 0
        self._active_background = 0
        self._active_by_dimension: dict[
            tuple[str, str, str], int] = defaultdict(int)
        self._wait_samples: dict[
            tuple[str, str, str], deque[float]] = defaultdict(
                lambda: deque(maxlen=4096))
        self._queue: deque[_Waiter] = deque()
        self._sequence = itertools.count()
        self._completion_times: deque[float] = deque(maxlen=4096)
        self.priority_aging_interval_seconds = max(
            0.001, float(priority_aging_interval_seconds))
        self.max_priority_boost = max(0, int(max_priority_boost))
        self.class_limits = class_limits or ClassLimits()
        self._active_by_class: dict[CapacityClass, int] = {}
        self._condition = asyncio.Condition()

    async def acquire(
        self,
        task_id: str,
        *,
        scheduling_class: TaskSchedulingClass | str,
        attribution: UsageAttribution | None = None,
        priority: TaskPriority | str = TaskPriority.NORMAL,
        capacity_class: CapacityClass | str = CapacityClass.USER_TASK,
    ) -> None:
        resolved = TaskSchedulingClass(scheduling_class)
        loop = asyncio.get_running_loop()
        waiter = _Waiter(
            task_id=task_id,
            scheduling_class=resolved,
            sequence=next(self._sequence),
            future=loop.create_future(),
            attribution=attribution or UsageAttribution(),
            queued_at=time.monotonic(),
            priority=TaskPriority(priority),
            capacity_class=CapacityClass(capacity_class),
        )
        async with self._condition:
            self._queue.append(waiter)
            self._dispatch()
        await waiter.future

    async def release(
        self,
        task_id: str,
        *,
        scheduling_class: TaskSchedulingClass | str,
        attribution: UsageAttribution | None = None,
        priority: TaskPriority | str = TaskPriority.NORMAL,
        capacity_class: CapacityClass | str = CapacityClass.USER_TASK,
    ) -> None:
        del task_id, priority
        resolved = TaskSchedulingClass(scheduling_class)
        async with self._condition:
            self._active = max(0, self._active - 1)
            if resolved is TaskSchedulingClass.BACKGROUND:
                self._active_background = max(
                    0, self._active_background - 1)
            self._decrement_active_class(capacity_class)
            self._decrement_active_dimension(
                attribution or UsageAttribution())
            self._completion_times.append(time.monotonic())
            self._dispatch()
            self._condition.notify_all()

    def snapshot(self) -> dict[str, float]:
        waits = self.wait_percentiles()
        return {
            "active": float(self._active),
            "max_active": float(self.effective_max_active),
            "queued": float(len(self._queue)),
            "saturation": self._active / max(1, self.effective_max_active),
            "active_background": float(self._active_background),
            "active_user_tasks": float(
                self._active_by_class.get(CapacityClass.USER_TASK, 0)),
            "active_subagents": float(
                self._active_by_class.get(CapacityClass.SUBAGENT, 0)),
            "class_total": float(
                self.class_limits.total
                if self.class_limits.total is not None else -1),
            "queue_wait_p95_ms": waits[0],
            "queue_wait_p99_ms": waits[1],
            "completion_rate_per_second": self.completion_rate_per_second(),
        }

    def wait_percentiles(self) -> tuple[float, float]:
        samples = tuple(
            sample
            for values in self._wait_samples.values()
            for sample in values
        )
        if not samples:
            return 0.0, 0.0
        return _percentile(samples, 0.95), _percentile(samples, 0.99)

    def completion_rate_per_second(
        self,
        window_seconds: float = 60.0,
    ) -> float:
        cutoff = time.monotonic() - max(1.0, float(window_seconds))
        recent = [item for item in self._completion_times if item >= cutoff]
        return len(recent) / max(1.0, float(window_seconds))

    def fairness_snapshot(self) -> tuple[FairnessMetrics, ...]:
        keys = set(self._active_by_dimension)
        keys.update(self._wait_samples)
        keys.update(
            attribution_key(waiter.attribution)
            for waiter in self._queue
            if not waiter.future.cancelled()
        )
        queued: dict[tuple[str, str, str], int] = {key: 0 for key in keys}
        for waiter in self._queue:
            if not waiter.future.cancelled():
                key = attribution_key(waiter.attribution)
                queued[key] = queued.get(key, 0) + 1
        output: list[FairnessMetrics] = []
        for key in sorted(keys):
            samples = tuple(self._wait_samples.get(key, ()))
            output.append(FairnessMetrics(
                project_id=key[0],
                agent_id=key[1],
                task_type=key[2],
                active_slots=self._active_by_dimension.get(key, 0),
                queued_tasks=queued.get(key, 0),
                wait_samples=len(samples),
                queue_wait_p95_ms=_percentile(samples, 0.95),
                queue_wait_p99_ms=_percentile(samples, 0.99),
            ))
        return tuple(output)

    @property
    def effective_max_active(self) -> int:
        total = self.class_limits.total
        if total is not None:
            return max(0, int(total))
        per_class = [max(0, int(value))
                     for value in self.class_limits.per_class.values()]
        if per_class:
            return sum(per_class)
        return self.max_active

    def _dispatch(self) -> None:
        self._prune_cancelled()
        while self._active < self.effective_max_active:
            waiter = self._next_eligible_waiter()
            if waiter is None:
                return
            self._active += 1
            key = waiter_key(waiter)
            self._active_by_dimension[key] += 1
            self._wait_samples[key].append(max(
                0.0, (time.monotonic() - waiter.queued_at) * 1000.0))
            if waiter.scheduling_class is TaskSchedulingClass.BACKGROUND:
                self._active_background += 1
            self._increment_active_class(waiter.capacity_class)
            if not waiter.future.done():
                waiter.future.set_result(None)

    def _next_eligible_waiter(self) -> _Waiter | None:
        eligible = [
            waiter for waiter in self._queue
            if not waiter.future.cancelled()
            and self._class_allows(waiter)
        ]
        if not eligible:
            return None
        now = time.monotonic()
        best_priority = max(
            self._effective_priority(waiter, now)
            for waiter in eligible
        )
        highest = [
            waiter for waiter in eligible
            if self._effective_priority(waiter, now) == best_priority
        ]
        highest.sort(key=lambda item: item.sequence)
        chosen = highest[0]
        reserved_reached = (
            self._active
            >= self.effective_max_active - self.background_reserved_slots
        )
        if (
            chosen.scheduling_class is TaskSchedulingClass.BACKGROUND
            and reserved_reached
        ):
            foreground = [
                waiter for waiter in eligible
                if waiter.scheduling_class is not TaskSchedulingClass.BACKGROUND
            ]
            if foreground:
                foreground.sort(key=lambda item: item.sequence)
                chosen = foreground[0]
        self._queue.remove(chosen)
        return chosen

    def _class_allows(self, waiter: _Waiter) -> bool:
        class_limit = self.class_limits.limit_for(waiter.capacity_class)
        if class_limit is not None and (
                self._active_by_class.get(waiter.capacity_class, 0)
                >= class_limit):
            return False
        total = self.class_limits.total
        if total is not None and self._active >= total:
            return False
        return True

    def _increment_active_class(
        self,
        capacity_class: CapacityClass,
    ) -> None:
        resolved = CapacityClass(capacity_class)
        self._active_by_class[resolved] = (
            self._active_by_class.get(resolved, 0) + 1)

    def _decrement_active_class(self, capacity_class: object) -> None:
        resolved = CapacityClass(capacity_class)
        active = self._active_by_class.get(resolved, 0)
        if active <= 1:
            self._active_by_class.pop(resolved, None)
        else:
            self._active_by_class[resolved] = active - 1

    def class_snapshot(self) -> Mapping[str, int]:
        return {
            CapacityClass.USER_TASK.value: int(
                self._active_by_class.get(CapacityClass.USER_TASK, 0)),
            CapacityClass.SUBAGENT.value: int(
                self._active_by_class.get(CapacityClass.SUBAGENT, 0)),
        }

    def _decrement_active_dimension(
        self,
        attribution: UsageAttribution,
    ) -> None:
        key = attribution_key(attribution)
        active = self._active_by_dimension.get(key, 0)
        if active <= 1:
            self._active_by_dimension.pop(key, None)
        else:
            self._active_by_dimension[key] = active - 1

    def _effective_priority(self, waiter: _Waiter, now: float) -> int:
        waited = max(0.0, now - waiter.queued_at)
        aging = int(waited / self.priority_aging_interval_seconds)
        return waiter.priority.score + min(
            self.max_priority_boost, aging)

    def _prune_cancelled(self) -> None:
        self._queue = deque(
            waiter for waiter in self._queue
            if not waiter.future.cancelled()
        )


def waiter_key(waiter: _Waiter) -> tuple[str, str, str]:
    return attribution_key(waiter.attribution)


def attribution_key(
    attribution: UsageAttribution,
) -> tuple[str, str, str]:
    return (
        attribution.project_id,
        attribution.agent_id,
        attribution.task_type,
    )


def _percentile(samples: tuple[float, ...], ratio: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    index = min(
        len(ordered) - 1,
        max(0, int(round((len(ordered) - 1) * ratio))),
    )
    return round(ordered[index], 3)


__all__ = ["LocalFairTaskScheduler"]
