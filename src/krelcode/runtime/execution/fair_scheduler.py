"""Tenant-aware fair scheduling for runtime task execution."""

from __future__ import annotations

import asyncio
import itertools
import time
from collections import defaultdict, deque
from dataclasses import dataclass

from ...contracts.capacity import TaskSchedulingClass


@dataclass
class _Waiter:
    task_id: str
    tenant_id: str
    scheduling_class: TaskSchedulingClass
    sequence: int
    future: asyncio.Future[None]


class LocalFairTaskScheduler:
    def __init__(
        self,
        *,
        max_active: int,
        max_active_per_tenant: int,
        background_reserved_slots: int = 1,
    ) -> None:
        self.max_active = max(1, int(max_active))
        self.max_active_per_tenant = max(1, int(max_active_per_tenant))
        self.background_reserved_slots = min(
            self.max_active - 1,
            max(0, int(background_reserved_slots)),
        )
        self._active = 0
        self._active_by_tenant: dict[str, int] = defaultdict(int)
        self._active_background = 0
        self._queues: dict[str, deque[_Waiter]] = defaultdict(deque)
        self._sequence = itertools.count()
        self._last_served: dict[str, float] = {}
        self._condition = asyncio.Condition()

    async def acquire(
        self,
        task_id: str,
        *,
        tenant_id: str,
        scheduling_class: TaskSchedulingClass | str,
    ) -> None:
        resolved = TaskSchedulingClass(scheduling_class)
        loop = asyncio.get_running_loop()
        waiter = _Waiter(
            task_id=task_id,
            tenant_id=tenant_id or "__default__",
            scheduling_class=resolved,
            sequence=next(self._sequence),
            future=loop.create_future(),
        )
        async with self._condition:
            self._queues[waiter.tenant_id].append(waiter)
            self._dispatch()
        await waiter.future

    async def release(
        self,
        task_id: str,
        *,
        tenant_id: str,
        scheduling_class: TaskSchedulingClass | str,
    ) -> None:
        resolved = TaskSchedulingClass(scheduling_class)
        tenant = tenant_id or "__default__"
        async with self._condition:
            self._active = max(0, self._active - 1)
            active = self._active_by_tenant.get(tenant, 0)
            if active <= 1:
                self._active_by_tenant.pop(tenant, None)
            else:
                self._active_by_tenant[tenant] = active - 1
            if resolved is TaskSchedulingClass.BACKGROUND:
                self._active_background = max(
                    0, self._active_background - 1)
            self._last_served[tenant] = time.monotonic()
            self._dispatch()
            self._condition.notify_all()

    def snapshot(self) -> dict[str, float]:
        return {
            "active": float(self._active),
            "max_active": float(self.max_active),
            "queued": float(sum(
                len(queue) for queue in self._queues.values())),
            "saturation": self._active / self.max_active,
            "active_background": float(self._active_background),
        }

    def _dispatch(self) -> None:
        blocked_tenants: set[str] = set()
        while self._active < self.max_active:
            tenant_id, waiter = self._next_waiter(blocked_tenants)
            if waiter is None:
                return
            if (
                self._active_by_tenant[tenant_id]
                >= self.max_active_per_tenant
            ):
                self._queues[tenant_id].appendleft(waiter)
                blocked_tenants.add(tenant_id)
                continue
            if (
                waiter.scheduling_class is TaskSchedulingClass.BACKGROUND
                and self._active >= (
                    self.max_active - self.background_reserved_slots)
                and self._has_non_background_waiter(
                    blocked_tenants | {tenant_id})
            ):
                self._queues[tenant_id].appendleft(waiter)
                blocked_tenants.add(tenant_id)
                continue
            self._active += 1
            self._active_by_tenant[tenant_id] += 1
            if waiter.scheduling_class is TaskSchedulingClass.BACKGROUND:
                self._active_background += 1
            self._last_served[tenant_id] = time.monotonic()
            if not waiter.future.done():
                waiter.future.set_result(None)

    def _next_waiter(
        self,
        excluded_tenants: set[str] | None = None,
    ) -> tuple[str, _Waiter | None]:
        excluded = excluded_tenants or set()
        candidates = [
            tenant for tenant, queue in self._queues.items()
            if tenant not in excluded
            if any(not item.future.cancelled() for item in queue)
        ]
        if not candidates:
            return "", None
        candidates.sort(key=lambda tenant: (
            self._last_served.get(tenant, 0.0),
            tenant,
        ))
        tenant_id = candidates[0]
        queue = self._queues[tenant_id]
        while queue and queue[0].future.cancelled():
            queue.popleft()
        if not queue:
            self._queues.pop(tenant_id, None)
            return tenant_id, None
        return tenant_id, queue.popleft()

    def _has_non_background_waiter(
        self,
        excluded_tenants: set[str] | None = None,
    ) -> bool:
        excluded = excluded_tenants or set()
        return any(
            item.scheduling_class is not TaskSchedulingClass.BACKGROUND
            for tenant, queue in self._queues.items()
            if tenant not in excluded
            for item in queue
        )


__all__ = ["LocalFairTaskScheduler"]
