"""Scheduling reconciliation using task state as the authority."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Sequence

from krelcode.contracts.runtime_state import RuntimeTaskStatus
from ...contracts.task_notifications import (
    TaskExecutorObservationPort,
    TaskNotificationSourcePort,
    TaskReconciliationAction,
    TaskReconciliationResult,
)


class TaskSchedulingReconciler:
    """Read authoritative state after lost hints or failed executor probes."""

    def __init__(
        self,
        runtime: Any,
        *,
        notification_source: TaskNotificationSourcePort | None = None,
        executor_observation: TaskExecutorObservationPort | None = None,
    ) -> None:
        self.runtime = runtime
        self.notification_source = notification_source
        self.executor_observation = executor_observation
        self._cursors: dict[str, int] = {}

    async def reconcile(
        self,
        task_id: str,
        *,
        after_sequence: int | None = None,
    ) -> TaskReconciliationResult:
        cursor = (
            self._cursors.get(task_id, 0)
            if after_sequence is None else max(0, int(after_sequence))
        )
        page = (
            self.notification_source.poll(
                task_id,
                after_sequence=cursor,
            )
            if self.notification_source is not None else None
        )
        if page is not None:
            self._cursors[task_id] = max(
                cursor, page.latest_sequence)
        action = (
            TaskReconciliationAction.REFRESH_AUTHORITATIVE_STATE
            if page is not None and page.lost_events
            else TaskReconciliationAction.NONE
        )
        reason = "notification cursor gap" if page and page.lost_events else ""
        observation_error = ""
        if self.executor_observation is not None:
            try:
                await self.executor_observation.observe_task(task_id)
            except Exception as exc:
                observation_error = f"{type(exc).__name__}: {exc}"
        state = self.runtime.inspect(task_id)
        lease_valid = (
            state.status.terminal
            or state.lease is None
            or state.lease.expires_at <= 0
            or state.lease.expires_at > time.time()
        )
        if (
            state.status is RuntimeTaskStatus.RUNNING
            and not lease_valid
        ):
            action = TaskReconciliationAction.REQUIRE_RECOVERY
            reason = "running task lease has expired"
        elif observation_error:
            action = TaskReconciliationAction.EXECUTOR_STATUS_UNKNOWN
            reason = (
                "executor status query failed; authoritative task state "
                f"was reread: {observation_error}"
            )
        return TaskReconciliationResult(
            task_id=task_id,
            action=action,
            state=state,
            notification_page=page,
            lease_valid=lease_valid,
            reason=reason,
        )

    async def run_once(
        self,
        task_ids: Sequence[str],
        *,
        after_sequences: dict[str, int] | None = None,
    ) -> tuple[TaskReconciliationResult, ...]:
        cursors = after_sequences or {}
        return tuple([
            await self.reconcile(
                task_id,
                after_sequence=cursors.get(task_id),
            )
            for task_id in dict.fromkeys(task_ids)
        ])

    async def run(
        self,
        task_ids: Callable[[], Sequence[str]],
        *,
        stop_event: asyncio.Event,
        interval_seconds: float = 5.0,
    ) -> None:
        while not stop_event.is_set():
            await self.run_once(task_ids())
            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=max(0.05, float(interval_seconds)),
                )
            except asyncio.TimeoutError:
                continue


__all__ = ["TaskSchedulingReconciler"]
