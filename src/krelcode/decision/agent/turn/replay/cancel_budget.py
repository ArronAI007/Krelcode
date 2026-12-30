"""取消收尾的时间预算与可见事实（``contracts/cancel-budget.md``）。

为什么单独成模块：``loop_runner.py`` 已接近 800 行上限，而"收尾必须有上界"
是一块自带不变量的独立逻辑；放在这里还能被 doctor / reconciler 复用。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

from krelcode.core.events import (
    ErrorClassified,
    RunCancelled,
    TaskStateChanged,
)

__all__ = [
    "DEFAULT_CANCEL_FINISH_BUDGET_SECONDS",
    "cancel_finish_budget_seconds",
    "emit_cancel_timeout",
    "finish_cancel_turn",
    "persist_terminal_checkpoint",
    "run_bounded",
]


DEFAULT_CANCEL_FINISH_BUDGET_SECONDS = 10.0


def cancel_finish_budget_seconds(host: object) -> float:
    """取消收尾的预算（秒）。0 表示不设上界（仅测试/兼容用）。"""

    direct = getattr(host, "cancel_finish_budget_seconds", None)
    if isinstance(direct, (int, float)):
        return max(0.0, float(direct))
    settings = getattr(host, "settings", None)
    delivery = getattr(settings, "event_delivery", None)
    configured = getattr(delivery, "cancel_finish_budget_seconds", None)
    if isinstance(configured, (int, float)):
        return max(0.0, float(configured))
    return DEFAULT_CANCEL_FINISH_BUDGET_SECONDS


async def run_bounded(awaitable: Awaitable[object], deadline: float) -> object:
    """按绝对 deadline 执行；``deadline<=0`` 表示不设上界。"""

    if deadline <= 0:
        return await awaitable
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise asyncio.TimeoutError
    return await asyncio.wait_for(awaitable, timeout=remaining)


async def emit_cancel_timeout(
    host: Any,
    turn_id: str,
    residual_state: str,
) -> None:
    """收尾超时的可见事实（fail-visible，不 fail-open）。"""

    await host._emit(ErrorClassified(
        category="internal",
        code="cancel_finish_timeout",
        message=(
            "取消收尾超出预算，残留阶段: " + residual_state),
        source="loop",
        retryable=False,
        requires_user=True,
        recovery_options=("reconcile", "force_kill"),
        details={
            "residual_state": residual_state,
            "turn_id": turn_id,
        },
    ))

async def persist_terminal_checkpoint(
    host: Any,
    turn_id: str,
    phase: str,
) -> str:
    """Unified finalizer phase 1: checkpoint must precede state/events.

    Resource release (fences, capacity, environment leases, process pools)
    happens in task runtime / environment lifecycle after the terminal state
    is durably recorded.
    """
    from .progress import save_progress_checkpoint

    return await save_progress_checkpoint(
        host, turn_id, phase, include_workspace=True)


async def finish_cancel_turn(runner: Any) -> str:
    """Gracefully close a cancelled turn within the cancel finish budget."""
    from krelcode.contracts.loop import LoopTerminationReason

    host = runner.host
    host._turn_abort_signal.cancel()
    host._repair_after_cancel()
    budget = cancel_finish_budget_seconds(host)
    deadline = time.monotonic() + budget if budget > 0 else 0.0
    residual = ""
    steps: tuple[tuple[str, Callable[[], Awaitable[object]]], ...] = (
        (
            "progress_checkpoint",
            lambda: persist_terminal_checkpoint(
                host, runner.turn_id, "cancelled"),
        ),
        (
            "state_write",
            lambda: runner.state.fail(
                LoopTerminationReason.CANCELLED,
                "turn cancelled",
            ),
        ),
        (
            "event_emit",
            lambda: host._emit(TaskStateChanged(
                task_id=runner.task_id,
                state="cancelled",
                previous_state="running",
                reason="turn cancelled",
                turn_id=runner.turn_id,
            )),
        ),
        (
            "event_emit",
            lambda: host._emit(RunCancelled(turn_id=runner.turn_id)),
        ),
    )
    for label, step in steps:
        if deadline and time.monotonic() >= deadline:
            residual = residual or label
            continue
        try:
            await run_bounded(step(), deadline)
        except asyncio.TimeoutError:
            residual = residual or label
    if residual:
        await emit_cancel_timeout(host, runner.turn_id, residual)
    return residual
