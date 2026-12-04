"""Wait timeout and Wake Inbox execution loop."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from typing import Callable, Mapping, Optional

from ....contracts.waiting import (
    WaitExecutionHandlerPort,
    WaitExecutionPolicy,
    WaitRecord,
    WaitRecordStorePort,
    WaitTimeoutAction,
    WakeEvent,
    WakeInboxPort,
)


class WaitRecordExecutor:
    def __init__(
        self,
        store: WaitRecordStorePort,
        inbox: WakeInboxPort,
        handler: WaitExecutionHandlerPort,
        *,
        policy: WaitExecutionPolicy | None = None,
        interval_seconds: float = 1.0,
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.store = store
        self.inbox = inbox
        self.handler = handler
        self.policy = policy or WaitExecutionPolicy()
        self.interval_seconds = max(0.1, float(interval_seconds))
        self.log = log or (lambda _text: None)
        self._task: Optional[asyncio.Task[None]] = None

    async def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(
            self._run(), name="wait-record-executor")

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def run_once(self, *, now: float | None = None) -> tuple[str, ...]:
        current = time.time() if now is None else float(now)
        changed: list[str] = []
        await self._drain_wakes(current, changed)
        pending = self.store.find_pending()
        poll_wait = getattr(self.handler, "poll_wait", None)
        polled_terminal: set[str] = set()
        for record in pending:
            poll_at = _float(record.metadata.get("next_poll_at"))
            external_ref = record.metadata.get("external_ref")
            if (
                not isinstance(external_ref, Mapping)
                or poll_at <= 0
                or current < poll_at
                or not callable(poll_wait)
            ):
                continue
            if await poll_wait(record):
                self.store.resolve(record.wait_id)
                changed.append(record.wait_id)
                polled_terminal.add(record.wait_id)
        for record in pending:
            if record.wait_id in polled_terminal:
                continue
            if (
                record.deadline_at is None
                or current < record.deadline_at
                or (
                    record.last_timeout_action_at is not None
                    and record.last_timeout_action_at >= record.deadline_at
                )
            ):
                continue
            changed.append(await self._execute_timeout(record, current))
        return tuple(item for item in changed if item)
    async def _drain_wakes(
        self,
        now: float,
        changed: list[str],
    ) -> None:
        for event in self.inbox.find_pending():
            record = self._find_wait(event)
            if record is None:
                continue
            updated = replace(
                record,
                wake_event_id=event.event_id,
            )
            self.store.update(updated)
            delivered = await self.handler.deliver_wake(event, updated)
            if delivered:
                self.store.resolve(updated.wait_id)
                self.inbox.mark_delivered(event.event_id)
                changed.append(updated.wait_id)
            else:
                self.inbox.mark_rejected(event.event_id)

    def _find_wait(self, event: WakeEvent) -> WaitRecord | None:
        if event.wait_id:
            record = self.store.get(event.wait_id)
            if record is not None:
                return record
        if event.resume_token:
            record = self.store.find_by_token(event.resume_token)
            if record is not None:
                return record
        pending = self.store.find_pending(task_id=event.task_id)
        return pending[0] if pending else None

    async def _execute_timeout(
        self,
        record: WaitRecord,
        now: float,
    ) -> str:
        action = WaitTimeoutAction(record.timeout_action)
        if action is WaitTimeoutAction.KEEP_WAITING:
            self.store.update(replace(
                record,
                deadline_at=now + self.policy.timeout_extension_seconds,
                timeout_attempts=record.timeout_attempts + 1,
                last_timeout_action_at=now,
            ))
            return record.wait_id
        if action is WaitTimeoutAction.RESUME:
            if await self.handler.resume_wait(record):
                self.store.resolve(record.wait_id)
            else:
                self._mark_attempt(record, now)
            return record.wait_id
        if action is WaitTimeoutAction.FAIL:
            await self.handler.fail_wait(record)
            self.store.expire(record.wait_id)
            return record.wait_id
        await self.handler.escalate_wait(record)
        self._mark_attempt(record, now)
        return record.wait_id

    def _mark_attempt(self, record: WaitRecord, now: float) -> None:
        self.store.update(replace(
            record,
            timeout_attempts=record.timeout_attempts + 1,
            last_timeout_action_at=now,
        ))

    async def _run(self) -> None:
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log(
                    f"[wait] execution failed: "
                    f"{type(exc).__name__}: {exc}")
            await asyncio.sleep(self.interval_seconds)


def _float(value: object) -> float:
    try:
        return float(str(value)) if value not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


__all__ = ["WaitRecordExecutor"]
