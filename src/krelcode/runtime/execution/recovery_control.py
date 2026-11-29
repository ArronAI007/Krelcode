"""Recovery preflight orchestration and continuation projection commits."""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any, Mapping, Optional, cast

from ...contracts.runtime import (
    RuntimeTask,
    RuntimeTaskExecutorPort,
    RuntimeTaskRecoveryContextPort,
    RuntimeTaskState,
)
from ...contracts.task_lifecycle import (
    TaskContinuation,
    TaskRecoveryCheck,
    TaskRecoveryDecision,
)
from .task_state_control import unsafe_checkpoint_recovery


async def prepare_and_verify_recovery(
    runtime: Any,
    task_id: str,
    task: RuntimeTask,
    state: RuntimeTaskState,
    executor: RuntimeTaskExecutorPort,
) -> TaskRecoveryDecision:
    binder = (
        executor
        if isinstance(executor, RuntimeTaskRecoveryContextPort)
        else None
    )
    if binder is not None:
        binder.bind_recovery_context(task)
    try:
        return await verify_recovery(runtime, task_id, task, state)
    finally:
        if binder is not None:
            binder.clear_recovery_context()


def commit_recovery_continuation(
    runtime: Any,
    task_id: str,
    state: RuntimeTaskState,
    continuation: Optional[TaskContinuation],
) -> RuntimeTaskState:
    if continuation is None:
        return state
    previous_status = _directive_statuses(state.continuation)
    runtime._states[task_id] = replace(
        state,
        continuation=continuation,
        sequence=state.sequence + 1,
        updated_at=time.time(),
    )
    for raw in continuation.directives:
        directive_id = str(raw.get("directive_id") or "")
        status = str(raw.get("status") or "")
        if (
            directive_id
            and status == "applied"
            and previous_status.get(directive_id) != "applied"
        ):
            application = raw.get("application")
            payload = (
                dict(application)
                if isinstance(application, Mapping)
                else {
                    "directive_id": directive_id,
                    "status": status,
                }
            )
            runtime.record_event(
                task_id,
                {"application": payload},
                event_type="directive_applied",
            )
    return cast(RuntimeTaskState, runtime.inspect(task_id))


async def verify_recovery(
    runtime: Any,
    task_id: str,
    task: RuntimeTask,
    state: RuntimeTaskState,
) -> TaskRecoveryDecision:
    continuation = state.continuation or task.continuation
    if (unsafe := unsafe_checkpoint_recovery(
            task_id, state.checkpoint, continuation)) is not None:
        return unsafe
    if runtime.recovery_verifier is not None:
        return cast(
            TaskRecoveryDecision,
            await runtime.recovery_verifier.verify(
                task, state, continuation),
        )
    checks: list[TaskRecoveryCheck] = []
    if not task.message and not task.application.goal:
        checks.append(TaskRecoveryCheck(
            code="objective",
            passed=False,
            reason="task objective missing",
        ))
    if state.deadline_at is not None and state.deadline_at <= time.time():
        checks.append(TaskRecoveryCheck(
            code="budget.deadline",
            passed=False,
            reason="task deadline already exhausted",
        ))
    failed = any(not item.passed for item in checks)
    return TaskRecoveryDecision(
        allowed=not failed,
        checks=tuple(checks),
        continuation=continuation,
        metadata={"task_id": task_id},
    )


def _directive_statuses(
    continuation: Optional[TaskContinuation],
) -> dict[str, str]:
    if continuation is None:
        return {}
    return {
        str(item.get("directive_id") or ""): str(item.get("status") or "")
        for item in continuation.directives
        if item.get("directive_id")
    }


__all__ = [
    "commit_recovery_continuation",
    "prepare_and_verify_recovery",
]
