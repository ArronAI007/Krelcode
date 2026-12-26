"""Orchestration-level concurrency ceiling shared by tasks and subagents.

Before this, two independent knobs bounded "how much work runs at once":

* ``runtime.max_concurrency`` (default 2) — task runtime slots;
* ``max_subagents`` (default 8) — the subagent semaphore.

They do not see each other, so a session could run 2 tasks × 8 subagents = 16
concurrent model streams with nothing bounding the total. This limiter adds the
missing *global* ceiling without changing either existing knob:

* ``total <= 0`` (default) means "no global limit" — behaviour is exactly as
  before, so existing deployments are unaffected;
* when set, a subagent slot is only granted while
  ``active_tasks + active_subagents < total``, so subagents yield to tasks.

Tasks themselves keep their own slots; the limiter only *observes* them, which
avoids touching the task runtime's scheduling loop (and its recovery semantics).
"""

from __future__ import annotations

import asyncio
from typing import Callable, Optional

from krelcode.contracts.orchestration_limiter import OrchestrationLimiterPort

__all__ = [
    "OrchestrationLimiter",
    "OrchestrationLimiterPort",
    "OrchestrationSnapshot",
]



class OrchestrationSnapshot:
    """Point-in-time view used by panels/metrics."""

    __slots__ = (
        "total", "active_tasks", "active_subagents", "waiting",
        "observation_error", "source", "basis",
    )

    def __init__(
        self,
        total: int,
        active_tasks: int,
        active_subagents: int,
        *,
        waiting: int = 0,
        observation_error: str = "",
        source: str = "",
        basis: str = "",
    ) -> None:
        self.total = total
        self.active_tasks = active_tasks
        self.active_subagents = active_subagents
        self.waiting = waiting
        self.observation_error = observation_error
        self.source = source
        self.basis = basis

    @property
    def active(self) -> int:
        return self.active_tasks + self.active_subagents

    @property
    def saturated(self) -> bool:
        return self.total > 0 and self.active >= self.total

    def as_dict(self) -> dict[str, object]:
        return {
            "total": self.total,
            "active_tasks": self.active_tasks,
            "active_subagents": self.active_subagents,
            "active": self.active,
            "saturated": self.saturated,
            "waiting": self.waiting,
            "observation_error": self.observation_error,
            "source": self.source,
            "basis": self.basis,
        }

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"OrchestrationSnapshot(total={self.total}, tasks={self.active_tasks}, "
            f"subagents={self.active_subagents})")


class OrchestrationLimiter:
    """Global ceiling for orchestrated work (tasks observed, subagents gated)."""

    def __init__(
        self,
        *,
        total: int = 0,
        task_active: Optional[Callable[[], int]] = None,
        poll_interval: float = 0.02,
        source: str = "",
        basis: str = "",
    ) -> None:
        self.total = max(0, int(total))
        self._task_active = task_active or (lambda: 0)
        # 事件唤醒优先，轮询只作兜底（任务侧槽位变化只能被观察，不会通知这里）。
        self._poll_interval = max(0.005, float(poll_interval))
        self._wakeup = asyncio.Event()
        self._active_subagents = 0
        self._waiters = 0
        self._observation_error = ""
        self._source = source
        self._basis = basis

    # -- observation -----------------------------------------------------
    @property
    def active_subagents(self) -> int:
        return self._active_subagents

    def snapshot(self) -> OrchestrationSnapshot:
        error = ""
        try:
            tasks = int(self._task_active())
        except Exception as exc:  # observation must never fail a turn, but must be visible
            tasks = 0
            error = f"{type(exc).__name__}: {exc}"
        self._observation_error = error
        return OrchestrationSnapshot(
            total=self.total,
            active_tasks=max(0, tasks),
            active_subagents=self._active_subagents,
            waiting=self._waiters,
            observation_error=error,
            source=self._source,
            basis=self._basis,
        )

    def _has_capacity(self) -> bool:
        if self.total <= 0:
            return True
        return self.snapshot().active < self.total

    # -- gating ----------------------------------------------------------
    async def acquire_subagent(self) -> None:
        """Wait until the global ceiling leaves room for one more subagent.

        ``release_subagent`` wakes waiters immediately; the bounded wait is only
        a fallback because task-side occupancy is observed, not signalled.
        """
        self._waiters += 1
        try:
            while not self._has_capacity():
                self._wakeup.clear()
                if self._has_capacity():
                    break
                try:
                    await asyncio.wait_for(
                        self._wakeup.wait(), timeout=self._poll_interval)
                except asyncio.TimeoutError:
                    pass
            self._active_subagents += 1
        finally:
            self._waiters -= 1

    def release_subagent(self) -> None:
        if self._active_subagents > 0:
            self._active_subagents -= 1
        self._wakeup.set()

    @property
    def waiting_subagents(self) -> int:
        return self._waiters
