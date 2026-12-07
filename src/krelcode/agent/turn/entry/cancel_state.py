"""取消收尾后的"仍在跑"判定。

物理 asyncio task 结束不等于任务结束：收尾超预算时运行时任务会停在
``CANCELLING`` 等待对账（``contracts/cancel-budget.md`` C-2.2）。此时若把
Runtime 当成空闲，就会允许同一个 Runtime 并发第二轮。
"""

from __future__ import annotations

from typing import Any

__all__ = ["cancel_pending"]


def cancel_pending(query: Any) -> bool:
    """该查询是否仍处于取消收尾中。"""
    if query is None:
        return False
    try:
        status = query.state.status
    except (KeyError, AttributeError):
        return False
    value = getattr(status, "value", status)
    return str(value) == "cancelling"
