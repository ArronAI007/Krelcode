"""查询事件流的投递分类与降级事实（US2）。

单一来源：**哪些事件可以在消费者跟不上时丢弃**。过去的实现把分类写在
``query.py`` 的 journal 过滤里，一旦别处再写一份就会出现"审计过滤"和
"投递过滤"不一致。这里把它固化成一处，并给出可断言的降级状态机：

    attached --(队列满且事件可重建)--> degraded --(补齐)--> attached
    attached --(不可重建事件等不到消费者)--> detached --(重新 attach)--> degraded

不变量（与 ``core/messages.py``/``contracts/loop.py`` 同一套语义）：

1. ``REBUILDABLE`` 只丢不阻塞；``DURABLE`` 永不丢，靠游标补齐；
2. 进入 ``degraded``/``detached`` 前必须先投递一条 ``EventStreamDegraded``；
3. 该降级事件自身属于 ``DURABLE``，不会再被丢弃。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from krelcode.core.events import (
    AgentEvent,
    LLMStreamDelta,
    LLMThinkingDelta,
    LLMToolCallArgumentsDelta,
    LLMToolCallStartedDelta,
    ToolOutputDelta,
    ToolProgress,
)
from krelcode.core.stream_events import EventStreamDegraded

__all__ = [
    "REBUILDABLE_EVENT_TYPES",
    "StreamDegradation",
    "is_rebuildable",
    "should_journal_event",
]

# 与 journal 过滤保持同一份定义：流式增量与进度是可重绘的，其余都是证据。
REBUILDABLE_EVENT_TYPES: tuple[type[AgentEvent], ...] = (
    LLMStreamDelta,
    LLMThinkingDelta,
    LLMToolCallStartedDelta,
    LLMToolCallArgumentsDelta,
    ToolOutputDelta,
    ToolProgress,
)


def is_rebuildable(event: AgentEvent) -> bool:
    return isinstance(event, REBUILDABLE_EVENT_TYPES)


def should_journal_event(event: AgentEvent) -> bool:
    """Streaming deltas are transient UI state; ToolProgress is coalesced."""
    return not is_rebuildable(event) or isinstance(event, ToolProgress)


@dataclass
class StreamDegradation:
    """一次查询会话的降级状态（可变，由投递路径独占更新）。"""

    mode: str = "attached"
    reason: str = ""
    dropped_count: int = 0
    cursor: int = 0
    durable_pending: bool = False
    _notified: bool = field(default=False, repr=False)

    def note_drop(self, count: int = 1) -> None:
        self.dropped_count += count
        if self.mode == "attached":
            self.mode = "degraded"
        if not self.reason:
            self.reason = "queue_full"

    def mark_timeout(self) -> None:
        self.mode = "detached"
        self.reason = self.reason or "consumer_slow"

    def note_durable_pending(self, cursor: int) -> None:
        self.durable_pending = True
        self.cursor = max(self.cursor, int(cursor))
        if self.mode == "attached":
            self.mode = "degraded"
            self.reason = self.reason or "consumer_slow"

    def settled(self) -> None:
        self.durable_pending = False

    def notice(self, *, turn_id: str) -> EventStreamDegraded:
        """生成（并只生成一次）降级事实。"""
        self._notified = True
        return EventStreamDegraded(
            reason=self.reason or "queue_full",
            dropped_count=self.dropped_count,
            cursor=self.cursor,
            mode=self.mode,
            turn_id=turn_id,
            durable_pending=self.durable_pending,
        )

    def take_notice(self, *, turn_id: str) -> EventStreamDegraded | None:
        """需要补发降级事实时返回它，否则 ``None``。"""
        if self.dropped_count <= 0 and not self.durable_pending:
            return None
        if self._notified and not self.durable_pending:
            return None
        return self.notice(turn_id=turn_id)
