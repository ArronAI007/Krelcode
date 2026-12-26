"""中止归还未送达输入（Wave B / US3，见 quickstart.md §4）。

守护："用户输入不会因为中止被吞掉"。历史里没有的输入必须回到可再发送的位置；
已并入历史的不得归还（否则会重复发送）。
"""

from __future__ import annotations

import asyncio
from typing import Any, List

import pytest

from krelcode.core.input_intent import DeliveryOutcome, InputIntent
from krelcode.core.input_inbox import InputInbox
from krelcode.core.messages import Message, SteeringInput


class _Controller:
    """只实现 repl_session 用到的两个方法。"""

    def __init__(self, leftovers: List[Any], inbox: InputInbox) -> None:
        self._leftovers = list(leftovers)
        self.loop = type("L", (), {
            "services": type("S", (), {
                "session": type("X", (), {"input_inbox": inbox})(),
            })(),
        })()

    def drain_steering(self) -> List[Any]:
        items, self._leftovers = self._leftovers, []
        return items

    async def stop(self) -> None:
        return None


def _runner(leftovers: List[Any], inbox: InputInbox) -> Any:
    from krelcode.state.session.repl_session import ReplSessionRunner

    runner = object.__new__(ReplSessionRunner)
    runner.controller = _Controller(leftovers, inbox)
    runner.queue = type("Q", (), {
        "_items": [],
        "appendleft": lambda self, item: self._items.insert(0, item),
        "__len__": lambda self: len(self._items),
        "__bool__": lambda self: bool(self._items),
        "popleft": lambda self: self._items.pop(0),
    })()
    notices: List[str] = []
    runner._on_notice = notices.append
    runner.notices = notices
    return runner


def test_unsent_inputs_returned_in_order() -> None:
    inbox = InputInbox()
    first = inbox.enqueue(InputIntent.STEERING, text="第一条插话")
    second = inbox.enqueue(InputIntent.STEERING, text="第二条插话")
    runner = _runner([SteeringInput("第一条插话"), SteeringInput("第二条插话")], inbox)

    runner.return_unsent_inputs()

    texts = [item.text for item in runner.queue._items]
    assert texts == ["第一条插话", "第二条插话"], "归还必须保持入队顺序"
    assert inbox.outcome(first.input_id) is DeliveryOutcome.RETURNED_TO_USER
    assert inbox.outcome(second.input_id) is DeliveryOutcome.RETURNED_TO_USER
    assert any("已保留 2 条" in note for note in runner.notices)


def test_returned_inputs_are_not_in_history() -> None:
    inbox = InputInbox()
    inbox.enqueue(InputIntent.STEERING, text="未送达")
    runner = _runner([SteeringInput("未送达")], inbox)
    history: List[Message] = []
    runner.history = history  # 归还路径不应触碰历史

    runner.return_unsent_inputs()

    assert history == [], "归还的输入不得写入历史"


def test_merged_inputs_are_not_returned() -> None:
    inbox = InputInbox()
    merged = inbox.enqueue(InputIntent.STEERING, text="已合并")
    inbox.mark_next_merged()
    runner = _runner([], inbox)  # runtime 队列里已经没有它

    runner.return_unsent_inputs()

    assert inbox.outcome(merged.input_id) is DeliveryOutcome.MERGED_IN_TURN
    assert runner.queue._items == [], "已合并的输入不得回到发送队列"


def test_return_works_during_pending_reconcile() -> None:
    """归还不得依赖取消收尾完成：CANCELLING 待对账时同样生效。"""
    inbox = InputInbox()
    item = inbox.enqueue(InputIntent.STEERING, text="收尾中也要还")
    runner = _runner([SteeringInput("收尾中也要还")], inbox)
    runner._pending_reconcile = True  # 语义占位：实现不应读取收尾状态

    runner.return_unsent_inputs()

    assert inbox.outcome(item.input_id) is DeliveryOutcome.RETURNED_TO_USER


def test_return_failure_is_visible() -> None:
    inbox = InputInbox()
    item = inbox.enqueue(InputIntent.STEERING, text="队列满了")
    result = inbox.return_unsent(accept=lambda _text: False)

    assert result.failed and result.failed[0].input_id == item.input_id
    assert inbox.outcome(item.input_id) is DeliveryOutcome.FAILED_VISIBLE


def test_should_auto_send_only_after_completed() -> None:
    from krelcode.state.session.repl_session import should_auto_send_queued

    assert should_auto_send_queued(completed=True, has_queue=True) is True
    assert should_auto_send_queued(completed=True, has_queue=False) is False
    assert should_auto_send_queued(completed=False, has_queue=True) is False, (
        "failed/cancelled 不得自动发送排队输入")


def test_return_is_idempotent() -> None:
    inbox = InputInbox()
    item = inbox.enqueue(InputIntent.STEERING, text="只还一次")
    first = inbox.return_unsent()
    second = inbox.return_unsent()

    assert [entry.input_id for entry in first.returned] == [item.input_id]
    assert second.returned == (), "重复归还不得产生重复条目"
