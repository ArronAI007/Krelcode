"""取消收尾的时间预算：超预算时留在 ``CANCELLING`` 并留下待对账证据。

为什么单独成模块：``task_runtime.py`` 已远超 800 行且是只降不升的棘轮条目，
收尾预算是一块自带不变量的独立逻辑（见 ``contracts/cancel-budget.md`` C-2.x）。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from typing import Optional

from krelcode.contracts.runtime_state import RuntimeTaskState, RuntimeTaskStatus
from krelcode.contracts.task_lifecycle import TaskErrorClass, TaskErrorInfo

__all__ = ["mark_pending_cancel", "reap_with_budget"]

PENDING_RECONCILE = "pending_reconcile"


async def reap_with_budget(
    task: Optional["asyncio.Task[object]"],
    budget_seconds: float,
) -> bool:
    """等待被取消的物理任务收尾；返回是否在预算内收完。"""

    if task is None or task.done():
        return True
    task.cancel()
    gathered = asyncio.gather(task, return_exceptions=True)
    try:
        if budget_seconds > 0:
            await asyncio.wait_for(gathered, timeout=budget_seconds)
        else:
            await gathered
    except asyncio.TimeoutError:
        return False
    return True


def mark_pending_cancel(
    state: RuntimeTaskState,
    *,
    residual_state: str = "task_reap",
) -> RuntimeTaskState:
    """把"收尾没做完"写成可对账的证据，而不是假装已取消。"""

    return replace(
        state,
        # 契约要求"停在 CANCELLING"：收尾超预算既不是终态也不是未开始。
        status=RuntimeTaskStatus.CANCELLING,
        error_info=TaskErrorInfo(
            category=TaskErrorClass.CANCELLED,
            message="cancel finish timeout; pending reconcile",
            details={
                PENDING_RECONCILE: True,
                "residual_state": residual_state,
            },
        ),
        sequence=state.sequence + 1,
        updated_at=time.time(),
    )
