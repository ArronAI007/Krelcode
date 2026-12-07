"""流式投递的降级事实。

为什么单独成模块：``core/events.py`` 已到 800 行边缘，而 ``EventStreamDegraded``
只在"消费者跟不上"这一条边界路径上出现，单独成模块可以同时避免体积棘轮与
"事件定义里混入投递策略"。

不变量（见 ``specs/003-harness-flow-audit/data-model.md`` §4/§7）：

1. 该事件自身属于 DURABLE，不得因再次降级而被丢弃；
2. 同一个 turn 内 ``cursor`` 单调不减；
3. 进入 ``degraded``/``detached`` 前必须先投递它，让消费者先看到缺口。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .events import AgentEvent

__all__ = ["EventStreamDegraded"]


@dataclass(frozen=True)
class EventStreamDegraded(AgentEvent):
    """一次流式投递降级：丢了什么、可靠游标在哪、当前是什么模式。"""

    reason: str = ""
    dropped_count: int = 0
    cursor: int = 0
    mode: str = "degraded"
    turn_id: str = ""
    durable_pending: bool = field(default=False, compare=False)
