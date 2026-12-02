"""Durable, content-light Environment lifecycle audit events."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import threading
from pathlib import Path
from typing import Awaitable, Callable, Mapping, Optional

from ...contracts.environment_runtime import (
    EnvironmentLifecyclePhase,
    EnvironmentLifecycleRecord,
)
from ...core.events import EnvironmentLifecycleChanged, EventBus


async def _await_record(result: Awaitable[object]) -> None:
    await result


class EnvironmentEventSink:
    def record(self, event: EnvironmentLifecycleRecord) -> object:
        raise NotImplementedError

    async def record_async(self, event: EnvironmentLifecycleRecord) -> None:
        result = self.record(event)
        if inspect.isawaitable(result):
            await result


class EnvironmentAuditLog(EnvironmentEventSink):
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()

    def record(self, event: EnvironmentLifecycleRecord) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor = os.open(
                self.path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o600,
            )
            with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(
                    event.to_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    default=str,
                ) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(self.path, 0o600)


class CallbackEnvironmentEventSink(EnvironmentEventSink):
    def __init__(
        self,
        callback: Callable[[EnvironmentLifecycleRecord], None],
    ) -> None:
        self.callback = callback

    def record(self, event: EnvironmentLifecycleRecord) -> None:
        self.callback(event)


class CompositeEnvironmentEventSink(EnvironmentEventSink):
    def __init__(self, sinks: tuple[EnvironmentEventSink, ...]) -> None:
        self.sinks = sinks

    def record(self, event: EnvironmentLifecycleRecord) -> None:
        for sink in self.sinks:
            try:
                result = sink.record(event)
                if inspect.isawaitable(result):
                    asyncio.get_running_loop().create_task(
                        _await_record(result))
            except Exception:
                continue

    async def record_async(self, event: EnvironmentLifecycleRecord) -> None:
        for sink in self.sinks:
            try:
                await sink.record_async(event)
            except Exception:
                continue


class EnvironmentBusEventSink(EnvironmentEventSink):
    """Publish lifecycle records as typed Agent events."""

    def __init__(self, bus: EventBus) -> None:
        self.bus = bus

    def record(
        self,
        event: EnvironmentLifecycleRecord,
    ) -> Awaitable[None]:
        return self.bus.emit(EnvironmentLifecycleChanged(
            environment_id=event.environment_id,
            action=event.action,
            state=event.state,
            phase=EnvironmentLifecyclePhase(event.phase).value,
            duration_ms=event.duration_ms,
            task_id=event.task_id,
            session_id=event.session_id,
            contract_digest=event.contract_digest,
            backend=event.backend,
            detail=dict(event.detail),
            trace_id=str(event.detail.get("trace_id") or ""),
            span_id=str(event.detail.get("span_id") or ""),
            parent_span_id=str(event.detail.get("parent_span_id") or ""),
            traceparent=str(event.detail.get("traceparent") or ""),
            source_timestamp=float(str(
                event.detail.get("source_timestamp") or 0.0)),
        ))


class EnvironmentEventRecorder:
    def __init__(self, sink: Optional[EnvironmentEventSink]) -> None:
        self.sink = sink

    def emit(
        self,
        *,
        environment_id: str,
        action: str,
        state: str,
        phase: EnvironmentLifecyclePhase | str = (
            EnvironmentLifecyclePhase.OTHER),
        duration_ms: Optional[float] = None,
        task_id: str = "",
        session_id: str = "",
        contract_digest: str = "",
        backend: str = "",
        detail: Optional[Mapping[str, object]] = None,
    ) -> None:
        if self.sink is None:
            return
        result = self.sink.record(self._record(
            environment_id=environment_id,
            action=action,
            state=state,
            phase=phase,
            duration_ms=duration_ms,
            task_id=task_id,
            session_id=session_id,
            contract_digest=contract_digest,
            backend=backend,
            detail=detail or {},
        ))
        if inspect.isawaitable(result):
            try:
                asyncio.get_running_loop().create_task(
                    _await_record(result))
            except RuntimeError:
                close = getattr(result, "close", None)
                if callable(close):
                    close()

    async def emit_async(
        self,
        *,
        environment_id: str,
        action: str,
        state: str,
        phase: EnvironmentLifecyclePhase | str = (
            EnvironmentLifecyclePhase.OTHER),
        duration_ms: Optional[float] = None,
        task_id: str = "",
        session_id: str = "",
        contract_digest: str = "",
        backend: str = "",
        detail: Optional[Mapping[str, object]] = None,
    ) -> None:
        if self.sink is None:
            return
        await self.sink.record_async(self._record(
            environment_id=environment_id,
            action=action,
            state=state,
            phase=phase,
            duration_ms=duration_ms,
            task_id=task_id,
            session_id=session_id,
            contract_digest=contract_digest,
            backend=backend,
            detail=detail or {},
        ))

    def _record(
        self,
        *,
        environment_id: str,
        action: str,
        state: str,
        phase: EnvironmentLifecyclePhase | str,
        duration_ms: Optional[float],
        task_id: str,
        session_id: str,
        contract_digest: str,
        backend: str,
        detail: Mapping[str, object],
    ) -> EnvironmentLifecycleRecord:
        return EnvironmentLifecycleRecord(
            environment_id=environment_id,
            action=action,
            state=state,
            phase=phase,
            duration_ms=duration_ms,
            task_id=task_id,
            session_id=session_id,
            contract_digest=contract_digest,
            backend=backend,
            detail={
                "plane": "execution",
                "component": "sandbox",
                **dict(detail),
            },
        )


__all__ = [
    "CallbackEnvironmentEventSink",
    "CompositeEnvironmentEventSink",
    "EnvironmentAuditLog",
    "EnvironmentBusEventSink",
    "EnvironmentEventRecorder",
    "EnvironmentEventSink",
]
