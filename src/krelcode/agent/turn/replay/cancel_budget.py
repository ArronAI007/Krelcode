"""取消收尾的时间预算与可见事实（``contracts/cancel-budget.md``）。

为什么单独成模块：``loop_runner.py`` 已接近 800 行上限，而"收尾必须有上界"
是一块自带不变量的独立逻辑；放在这里还能被 doctor / reconciler 复用。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable

from krelcode.core.events import ErrorClassified

__all__ = [
    "DEFAULT_CANCEL_FINISH_BUDGET_SECONDS",
    "cancel_finish_budget_seconds",
    "emit_cancel_timeout",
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
