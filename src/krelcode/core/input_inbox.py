"""排队输入的单一收件箱（意图 + 去向）。

为什么在 ``core``：``agent``（合并 steering 时要写去向）与 ``session``（中止时要归还）
都要用它，而 ``agent`` 与 ``session`` 之间、以及 ``session`` 与 ``runtime`` 之间都不允许
互相 import。``core`` 是两边都能看见的最低层，且这里没有任何 IO。

不变量（见 ``contracts/input-intents.md``）：

1. 一条输入恰好一个终态；``PENDING_CONFIRMATION`` 是唯一中间态。
2. 判定"已并入本轮"的唯一时机是合并成功那一刻（``mark_next_merged``）。
3. 已并 / 已排下一轮的输入不得再归还（防重复发送）。
4. ``return_unsent`` 幂等且保持入队顺序。
"""

from __future__ import annotations

import itertools
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Deque, Mapping, Optional, Sequence, Tuple

from .input_intent import (
    TERMINAL_OUTCOMES,
    DeliveryOutcome,
    InputIntent,
    QueuedInput,
)

__all__ = ["InputInbox", "InboxReturn"]


@dataclass(frozen=True)
class InboxReturn:
    """一次归还的结果：哪些输入回到用户手里、哪些失败可见。"""

    returned: Tuple[QueuedInput, ...] = ()
    failed: Tuple[QueuedInput, ...] = ()

    @property
    def counts(self) -> Tuple[int, int]:
        return len(self.returned), len(self.failed)


@dataclass
class InputInbox:
    """两条有序队列 + 每条输入的去向记录。"""

    _steering: Deque[QueuedInput] = field(default_factory=deque, repr=False)
    _follow_up: Deque[QueuedInput] = field(default_factory=deque, repr=False)
    _outcomes: dict[str, DeliveryOutcome] = field(default_factory=dict, repr=False)
    _by_id: dict[str, QueuedInput] = field(default_factory=dict, repr=False)
    _ids: "itertools.count[int]" = field(default_factory=lambda: itertools.count(1), repr=False)

    # -- 入队 --------------------------------------------------------------
    def enqueue(
        self,
        intent: InputIntent | str,
        *,
        text: str = "",
        images: Sequence[object] = (),
        directive: object | None = None,
        enqueued_at: float = 0.0,
        input_id: str = "",
    ) -> QueuedInput:
        resolved = InputIntent(intent)
        item = QueuedInput(
            input_id=input_id or f"input-{next(self._ids)}",
            intent=resolved,
            text=text,
            images=tuple(images),
            directive=directive,
            enqueued_at=enqueued_at,
        )
        if item.input_id in self._by_id:
            raise ValueError(f"重复的 input_id: {item.input_id}")
        self._by_id[item.input_id] = item
        if resolved is InputIntent.STEERING:
            self._steering.append(item)
        else:
            self._follow_up.append(item)
        return item

    # -- 去向 --------------------------------------------------------------
    def mark(self, input_id: str, outcome: DeliveryOutcome | str) -> bool:
        """写一条去向；终态不可改，重复写同一个值视为幂等成功。"""
        resolved = DeliveryOutcome(outcome)
        current = self._outcomes.get(input_id)
        if current is resolved:
            return False
        if current in TERMINAL_OUTCOMES:
            raise ValueError(
                f"输入 {input_id} 已是终态 {current.value}，不能改成 {resolved.value}")
        self._outcomes[input_id] = resolved
        if resolved in TERMINAL_OUTCOMES:
            self._drop(input_id)
        return True

    def mark_next_merged(self) -> QueuedInput | None:
        """把最早一条未终态的 steering 标为已并入本轮（合并成功时调用）。"""
        for item in list(self._steering):
            if self._outcomes.get(item.input_id) in TERMINAL_OUTCOMES:
                continue
            self.mark(item.input_id, DeliveryOutcome.MERGED_IN_TURN)
            return item
        return None

    def mark_follow_up_scheduled(self) -> Tuple[QueuedInput, ...]:
        """本轮 completed：把待发送的 follow_up 标为下一轮（返回被标记的条目）。"""
        scheduled: list[QueuedInput] = []
        for item in list(self._follow_up):
            if self._outcomes.get(item.input_id) in TERMINAL_OUTCOMES:
                continue
            self.mark(item.input_id, DeliveryOutcome.SCHEDULED_NEXT_TURN)
            scheduled.append(item)
        return tuple(scheduled)

    def mark_pending_confirmation(self) -> Tuple[QueuedInput, ...]:
        """上一轮 failed/cancelled：留在队列里等用户确认（中间态）。"""
        pending: list[QueuedInput] = []
        for item in (*self._steering, *self._follow_up):
            if self._outcomes.get(item.input_id) in TERMINAL_OUTCOMES:
                continue
            self.mark(item.input_id, DeliveryOutcome.PENDING_CONFIRMATION)
            pending.append(item)
        return tuple(pending)

    # -- 归还 --------------------------------------------------------------
    def return_unsent(
        self,
        *,
        accept: Optional[Callable[[str], bool]] = None,
    ) -> InboxReturn:
        """把未终态输入标为已归还（幂等）。

        ``accept`` 用来模拟"回收目标是否接受"：返回 ``False`` 的条目记为
        ``FAILED_VISIBLE``（可见失败，不静默丢）。默认全部接受。
        """
        returned: list[QueuedInput] = []
        failed: list[QueuedInput] = []
        for item in (*self._steering, *self._follow_up):
            outcome = self._outcomes.get(item.input_id)
            if outcome is DeliveryOutcome.RETURNED_TO_USER:
                continue
            if outcome in TERMINAL_OUTCOMES:
                continue
            if accept is not None and not accept(item.text):
                self.mark(item.input_id, DeliveryOutcome.FAILED_VISIBLE)
                failed.append(item)
                continue
            self.mark(item.input_id, DeliveryOutcome.RETURNED_TO_USER)
            returned.append(item)
        return InboxReturn(returned=tuple(returned), failed=tuple(failed))

    # -- 查询 --------------------------------------------------------------
    def outcome(self, input_id: str) -> DeliveryOutcome | None:
        return self._outcomes.get(input_id)

    def pending(self, intent: InputIntent | str | None = None) -> Tuple[QueuedInput, ...]:
        """未终态的输入（按入队顺序：steering 在前）。"""
        resolved = InputIntent(intent) if intent is not None else None
        items = [
            item for item in (*self._steering, *self._follow_up)
            if self._outcomes.get(item.input_id) not in TERMINAL_OUTCOMES
            and (resolved is None or item.intent is resolved)
        ]
        return tuple(items)

    def follow_ups(self) -> Tuple[QueuedInput, ...]:
        return tuple(
            item for item in self._follow_up
            if self._outcomes.get(item.input_id) not in TERMINAL_OUTCOMES)

    def snapshot(self) -> Mapping[str, object]:
        return {
            "pending_steering": len(self.pending(InputIntent.STEERING)),
            "pending_follow_up": len(self.follow_ups()),
            "outcomes": {
                key: value.value for key, value in self._outcomes.items()},
        }

    # -- 内部 --------------------------------------------------------------
    def _drop(self, input_id: str) -> None:
        for queue in (self._steering, self._follow_up):
            for item in list(queue):
                if item.input_id == input_id:
                    queue.remove(item)
                    return
