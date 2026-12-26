"""Handler registry for optional durable Task kind/version/phases."""

from __future__ import annotations

from typing import Awaitable, Callable

from krelcode.contracts.runtime_state import RuntimeTaskState
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.task_phase import TaskPhaseDescriptor

TaskPhaseHandler = Callable[
    [RuntimeTask, TaskPhaseDescriptor, RuntimeTaskState],
    Awaitable[str],
]
TaskPhaseKey = tuple[str, int, str]


class TaskPhaseHandlerNotFound(LookupError):
    pass


class TaskPhaseHandlerRegistry:
    """Resolve a handler by stable kind, schema version and phase entry."""

    def __init__(self) -> None:
        self._handlers: dict[TaskPhaseKey, TaskPhaseHandler] = {}

    def register(
        self,
        kind: str,
        version: int,
        phase: str,
        handler: TaskPhaseHandler,
    ) -> None:
        key = (str(kind).strip(), max(1, int(version)), str(phase).strip())
        if not all(key):
            raise ValueError("Task phase handler key 不能为空")
        existing = self._handlers.get(key)
        if existing is not None and existing is not handler:
            raise ValueError(f"Task phase handler 已注册: {key}")
        self._handlers[key] = handler

    def unregister(self, kind: str, version: int, phase: str) -> bool:
        key = (str(kind).strip(), max(1, int(version)), str(phase).strip())
        return self._handlers.pop(key, None) is not None

    def resolve(
        self,
        kind: str,
        version: int,
        phase: str,
    ) -> TaskPhaseHandler:
        key = (str(kind).strip(), max(1, int(version)), str(phase).strip())
        handler = self._handlers.get(key)
        if handler is None:
            raise TaskPhaseHandlerNotFound(
                f"没有 Task phase handler: {key}")
        return handler

    def resolve_for(
        self,
        task: RuntimeTask,
        state: RuntimeTaskState,
    ) -> TaskPhaseHandler:
        descriptor = state.phase or task.phase
        if descriptor is None:
            raise TaskPhaseHandlerNotFound("RuntimeTask 未声明 phase")
        return self.resolve(*descriptor.handler_key)


__all__ = [
    "TaskPhaseHandler",
    "TaskPhaseHandlerNotFound",
    "TaskPhaseHandlerRegistry",
    "TaskPhaseKey",
]
