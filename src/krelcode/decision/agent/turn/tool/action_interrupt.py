"""Action-only cooperative interruption at the execution boundary."""

from __future__ import annotations

import asyncio
from typing import Awaitable, Callable, Protocol, cast

from krelcode.contracts.tool import ActionInterrupted, ToolExecutionRuntime, TurnAbortSignal
from krelcode.contracts.tool_execution import ActionResultStatus, ToolExecutionResult, ToolIntent
from krelcode.core.events import ActionInterrupted as ActionInterruptedEvent
from krelcode.core.events import AgentEvent


class _InterruptHostPort(Protocol):
    _turn_abort_signal: TurnAbortSignal

    async def _emit(self, event: AgentEvent) -> None: ...


def interrupted_action_result(
    reason: str,
    *,
    action_id: str,
    source: str,
    runtime: ToolExecutionRuntime,
) -> ToolExecutionResult:
    return ToolExecutionResult(
        content=f"Action 已中断，Task 保持可恢复: {reason}",
        is_error=True,
        runtime=runtime,
        status=ActionResultStatus.CANCELLED,
        retryable=False,
        data={
            "action_id": action_id,
            "task_preserved": True,
            "reason": reason,
        },
        diagnostics={
            "source": source,
            "error_kind": "action_interrupted",
            "action_id": action_id,
        },
    )


async def execute_with_action_interrupt(
    host: _InterruptHostPort,
    execute: Callable[[], Awaitable[ToolExecutionResult]],
    intent: ToolIntent,
    *,
    action_id: str,
    source: str,
) -> ToolExecutionResult:
    signal = host._turn_abort_signal
    if signal.is_cancelled:
        if signal.action_only:
            return await _interrupted(host, intent, action_id, source, signal.reason)
        raise asyncio.CancelledError(signal.reason or "任务已中止")

    execution: asyncio.Future[ToolExecutionResult] = asyncio.ensure_future(
        execute())
    interrupt = asyncio.create_task(signal.wait())
    waiters = {
        cast(asyncio.Future[object], execution),
        cast(asyncio.Future[object], interrupt),
    }
    try:
        await asyncio.wait(
            waiters,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if interrupt.done() and not execution.done():
            execution.cancel()
            await asyncio.gather(execution, return_exceptions=True)
            if signal.action_only:
                return await _interrupted(
                    host, intent, action_id, source, signal.reason)
            raise asyncio.CancelledError(signal.reason or "任务已中止")
        try:
            return await execution
        except ActionInterrupted as exc:
            if not signal.action_only:
                raise
            return await _interrupted(
                host, intent, action_id, source, exc.reason)
    finally:
        # Outer Task.cancel() can arrive while we are waiting; without this
        # cleanup both helper tasks would outlive the turn and could keep a
        # subprocess or remote operation alive.
        if not interrupt.done():
            interrupt.cancel()
        await asyncio.gather(interrupt, return_exceptions=True)
        if not execution.done():
            execution.cancel()
        await asyncio.gather(execution, return_exceptions=True)


async def _interrupted(
    host: _InterruptHostPort,
    intent: ToolIntent,
    action_id: str,
    source: str,
    reason: str,
) -> ToolExecutionResult:
    await host._emit(ActionInterruptedEvent(
        action_id=action_id,
        tool_call_id=intent.call.id,
        reason=reason,
        task_preserved=True,
    ))
    return interrupted_action_result(
        reason,
        action_id=action_id,
        source=source,
        runtime=intent.runtime,
    )


__all__ = [
    "execute_with_action_interrupt",
    "interrupted_action_result",
]
