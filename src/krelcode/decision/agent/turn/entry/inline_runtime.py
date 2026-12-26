"""In-process task runtime used when no runtime daemon is configured."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from itertools import count
import time
from typing import Mapping, Optional
from krelcode.contracts.runtime_state import RuntimeTaskStatus
from krelcode.contracts.runtime_state import (
    RuntimeCheckpointRef,
    RuntimeStateRef,
    RuntimeTaskState,
)
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort, RuntimeTaskHandle
from krelcode.contracts.task_lifecycle import TaskContinuation, TaskEventCursor, TaskResultLocation
from krelcode.contracts.task_attachment import TaskAttachment
from krelcode.contracts.side_effects import SideEffectStatus, TaskSideEffectRecord
from krelcode.contracts.loop import WaitCondition
from krelcode.contracts.loop import WaitKind
from krelcode.decision.agent.turn.entry.loop import AgentLoop




class _InlineRuntimeHandle(RuntimeTaskHandle):
    """Compatibility handle when callers construct QueryEngine directly."""

    def __init__(
        self,
        runtime: "_InlineTaskRuntime",
        task_id: str,
        turn_id: str,
        task: asyncio.Task[str],
    ) -> None:
        self._runtime = runtime
        self._task_id = task_id
        self._turn_id = turn_id
        self._task = task

    @property
    def task_id(self) -> str:
        return self._task_id

    @property
    def turn_id(self) -> str:
        return self._turn_id

    @property
    def state(self) -> RuntimeTaskState:
        return self._runtime.inspect(self._task_id)

    @property
    def done(self) -> bool:
        return self._task.done()

    async def wait(self) -> str:
        return await self._task

    async def cancel(self) -> None:
        await self._runtime.cancel(self._task_id)

    async def pause(self) -> bool:
        return False

    async def resume(self) -> bool:
        return False


class _InlineTaskRuntime:
    """Small fallback for direct QueryEngine users.

    Production composition injects ``LocalTaskRuntime`` instead.  The fallback
    keeps the historical ``QueryEngine(loop)`` API working without making the
    production runtime path own AgentLoop internals.
    """

    def __init__(self) -> None:
        self._counter = count(1)
        self._states: dict[str, RuntimeTaskState] = {}
        self._tasks: dict[str, asyncio.Task[str]] = {}
        self._events: dict[str, list[Mapping[str, object]]] = {}

    def submit(
        self,
        task: RuntimeTask,
        executor: RuntimeTaskExecutorPort,
    ) -> RuntimeTaskHandle:
        task_id = (
            task.runtime_execution_id
            or task.task_id
            or f"execution-{next(self._counter)}"
        )
        asyncio_task = asyncio.get_running_loop().create_task(
            executor.execute(task),
            name=f"krelcode-inline-{task_id}",
        )
        self._tasks[task_id] = asyncio_task
        self._states[task_id] = RuntimeTaskState(
            task_id=task_id,
            turn_id=task.turn_id,
            status=RuntimeTaskStatus.RUNNING,
            business_task_id=task.business_task_id,
            runtime_execution_id=task_id,
            attribution_status=task.attribution_status,
            sequence=1,
            parent_task_id=task.parent_task_id,
            root_task_id=task.root_task_id or task_id,
            creator=task.creator or task.identity.principal_id,
            executor=task.executor or "inline",
            continuation=task.continuation,
            cancel_mode=task.cancel_mode,
            attribution=task.attribution.merged(
                task_id=task.business_task_id,
                business_task_id=task.business_task_id,
                runtime_execution_id=task_id,
                attribution_status=task.attribution_status,
            ),
            updated_at=time.time(),
        )
        self._events[task_id] = []
        asyncio_task.add_done_callback(
            lambda finished: self._finish(task_id, finished))
        return _InlineRuntimeHandle(
            self,
            task_id=task_id,
            turn_id=task.turn_id,
            task=asyncio_task,
        )

    async def cancel(self, task_id: str) -> bool:
        task = self._tasks.get(task_id)
        if task is None or task.done():
            return False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return True

    async def pause(self, task_id: str) -> bool:
        return False

    async def resume(self, task_id: str) -> bool:
        return False

    def inspect(self, task_id: str) -> RuntimeTaskState:
        return self._states[task_id]

    def record_progress(
        self,
        task_id: str,
        payload: Mapping[str, object],
        *,
        event_type: str = "task_progress",
        key: str = "",
    ) -> int:
        del key
        self.record_event(task_id, payload, event_type=event_type)
        return 1

    def flush_progress(self, task_id: str = "") -> int:
        del task_id
        return 0

    def state_ref(self, task_id: str) -> RuntimeStateRef:
        state = self.inspect(task_id)
        return RuntimeStateRef(
            state_id=f"{task_id}:{state.sequence}",
            task_id=task_id,
            turn_id=state.turn_id,
            sequence=state.sequence,
            updated_at=state.updated_at,
            checkpoint=state.checkpoint,
            workspace_id=state.workspace_id,
            execution_epoch=state.execution_epoch,
            fence_token=state.fence_token,
            environment_template_id=state.environment_template_id,
            environment_template_version=state.environment_template_version,
            environment_template_digest=state.environment_template_digest,
            dependency_lock_digest=state.dependency_lock_digest,
            base_snapshot_id=state.base_snapshot_id,
            reset_generation=state.reset_generation,
        )

    def checkpoint(self, task_id: str) -> Optional[RuntimeCheckpointRef]:
        return self.inspect(task_id).checkpoint

    def record_checkpoint(
        self,
        task_id: str,
        checkpoint: RuntimeCheckpointRef,
    ) -> RuntimeTaskState:
        current = self.inspect(task_id)
        updated = replace(
            current,
            checkpoint=checkpoint,
            sequence=current.sequence + 1,
            updated_at=time.time(),
        )
        self._states[task_id] = updated
        return updated

    def record_waiting(
        self,
        task_id: str,
        condition: WaitCondition,
    ) -> RuntimeTaskState:
        current = self.inspect(task_id)
        updated = replace(
            current,
            status=RuntimeTaskStatus.WAITING,
            sequence=current.sequence + 1,
            wait_reason=condition.reason,
            wait_kind=WaitKind(condition.kind).value,
            resume_token=condition.resume_token or condition.request_id,
            waiting_since=time.time(),
            updated_at=time.time(),
        )
        self._states[task_id] = updated
        return updated

    def record_resumed(self, task_id: str) -> RuntimeTaskState:
        current = self.inspect(task_id)
        if current.status is not RuntimeTaskStatus.WAITING:
            return current
        updated = replace(
            current,
            status=RuntimeTaskStatus.RUNNING,
            sequence=current.sequence + 1,
            resumed_at=time.time(),
            updated_at=time.time(),
        )
        self._states[task_id] = updated
        return updated

    async def recover(
        self,
        task_id: str,
        executor: RuntimeTaskExecutorPort,
    ) -> RuntimeTaskHandle:
        raise RuntimeError("inline runtime 不支持 durable recovery")

    def record_event(
        self,
        task_id: str,
        payload: Mapping[str, object],
        *,
        event_type: str = "",
    ) -> TaskEventCursor:
        current = self.inspect(task_id)
        sequence = current.event_cursor.sequence + 1
        cursor = TaskEventCursor(
            sequence=sequence,
            event_id=f"inline-{task_id}-{sequence}",
            updated_at=time.time(),
        )
        self._events.setdefault(task_id, []).append({
            "task_id": task_id,
            "sequence": sequence,
            "event_id": cursor.event_id,
            "event_type": event_type,
            "payload": dict(payload),
            "timestamp": cursor.updated_at,
        })
        self._states[task_id] = replace(
            current,
            event_cursor=cursor,
            sequence=current.sequence + 1,
            updated_at=time.time(),
        )
        return cursor

    def read_events(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1_000,
    ) -> tuple[Mapping[str, object], ...]:
        return tuple(
            item for item in self._events.get(task_id, ())
            if int(str(item.get("sequence") or 0)) > after_sequence
        )[:limit]

    def attach(self, task_id: str) -> TaskAttachment:
        state = self.inspect(task_id)
        return TaskAttachment(
            task_id=task_id,
            cursor=state.event_cursor,
            status=state.status.value,
            result=state.result,
            error=state.error_info,
            continuation=state.continuation,
            side_effects=state.side_effects,
            recovery_decision=state.recovery_decision,
            recovery_action=state.recovery_action.to_dict(),
        )

    def record_result(
        self,
        task_id: str,
        result: TaskResultLocation,
    ) -> RuntimeTaskState:
        current = self.inspect(task_id)
        updated = replace(
            current,
            result=result,
            sequence=current.sequence + 1,
            updated_at=time.time(),
        )
        self._states[task_id] = updated
        return updated

    def record_side_effect(
        self,
        task_id: str,
        side_effect: TaskSideEffectRecord,
    ) -> RuntimeTaskState:
        current = self.inspect(task_id)
        effects = tuple(
            side_effect if item.effect_id == side_effect.effect_id else item
            for item in current.side_effects
        )
        if not any(
            item.effect_id == side_effect.effect_id
            for item in current.side_effects
        ):
            effects = (*current.side_effects, side_effect)
        updated = replace(
            current,
            side_effects=effects,
            sequence=current.sequence + 1,
            updated_at=time.time(),
        )
        self._states[task_id] = updated
        return updated

    def update_side_effect(
        self,
        task_id: str,
        effect_id: str,
        status: SideEffectStatus | str,
        *,
        compensation: str = "",
        evidence: Optional[Mapping[str, object]] = None,
        preflight: Optional[Mapping[str, object]] = None,
    ) -> RuntimeTaskState:
        current = self.inspect(task_id)
        effects = tuple(
            replace(
                item,
                status=SideEffectStatus(status),
                compensation=compensation or item.compensation,
                preflight={
                    **dict(item.preflight),
                    **dict(preflight or {}),
                },
                evidence={
                    **dict(item.evidence),
                    **dict(evidence or {}),
                },
            )
            if item.effect_id == effect_id else item
            for item in current.side_effects
        )
        if not any(item.effect_id == effect_id for item in effects):
            raise KeyError(f"未知 side effect: {effect_id}")
        updated = replace(
            current,
            side_effects=effects,
            sequence=current.sequence + 1,
            updated_at=time.time(),
        )
        self._states[task_id] = updated
        return updated

    def record_continuation(
        self,
        task_id: str,
        continuation: TaskContinuation,
    ) -> RuntimeTaskState:
        current = self.inspect(task_id)
        updated = replace(
            current,
            continuation=continuation,
            sequence=current.sequence + 1,
            updated_at=time.time(),
        )
        self._states[task_id] = updated
        return updated

    def _finish(self, task_id: str, finished: asyncio.Task[str]) -> None:
        current = self._states[task_id]
        if finished.cancelled():
            status = RuntimeTaskStatus.CANCELLED
        elif finished.exception() is not None:
            status = RuntimeTaskStatus.FAILED
        else:
            status = RuntimeTaskStatus.COMPLETED
        self._states[task_id] = replace(
            current,
            status=status,
            sequence=current.sequence + 1,
            error=(
                f"{type(finished.exception()).__name__}: {finished.exception()}"
                if finished.exception() is not None else ""
            ),
            updated_at=time.time(),
        )
