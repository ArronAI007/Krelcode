"""输入意图与插入点（Wave B / US2，见 quickstart.md §3）。

守护两种意图的**行为差异**：steering 在本轮内合并、follow_up 永不进当前轮，
且语义不明时必须显式处理，不能"看实现运气"。
"""

from __future__ import annotations

import asyncio
from typing import Any, List

import pytest

from krelcode.core.input_intent import (
    TERMINAL_OUTCOMES,
    DeliveryOutcome,
    InputIntent,
    QueuedInput,
)
from krelcode.core.input_inbox import InputInbox
from krelcode.core.messages import Message


def test_intent_enum_has_exactly_two_values() -> None:
    assert {item.value for item in InputIntent} == {"steering", "follow_up"}


def test_queued_input_validates_identity() -> None:
    with pytest.raises(ValueError, match="input_id"):
        QueuedInput(input_id="", intent=InputIntent.STEERING)
    item = QueuedInput(input_id="i1", intent="follow_up", text="  继续  ")
    assert item.intent is InputIntent.FOLLOW_UP
    assert item.text == "  继续  "


def test_duplicate_input_id_is_rejected() -> None:
    inbox = InputInbox()
    inbox.enqueue(InputIntent.STEERING, text="a", input_id="dup")
    with pytest.raises(ValueError, match="重复的 input_id"):
        inbox.enqueue(InputIntent.STEERING, text="b", input_id="dup")


def test_steering_merges_only_at_safe_point() -> None:
    """合并时机由 consume_steering_queue 决定；inbox 只记录"合并成功"。"""
    inbox = InputInbox()
    first = inbox.enqueue(InputIntent.STEERING, text="插话一")
    second = inbox.enqueue(InputIntent.STEERING, text="插话二")

    assert [item.input_id for item in inbox.pending(InputIntent.STEERING)] == [
        first.input_id, second.input_id]

    merged = inbox.mark_next_merged()
    assert merged is not None and merged.input_id == first.input_id
    assert inbox.outcome(first.input_id) is DeliveryOutcome.MERGED_IN_TURN
    assert inbox.outcome(second.input_id) is None, "未到安全点就还没合并"

    inbox.mark_next_merged()
    assert inbox.pending(InputIntent.STEERING) == ()
    assert inbox.mark_next_merged() is None, "没有未合并的插话时不再写终态"


def test_merged_outcome_is_terminal_and_blocks_return() -> None:
    inbox = InputInbox()
    item = inbox.enqueue(InputIntent.STEERING, text="已合并")
    inbox.mark_next_merged()

    result = inbox.return_unsent()

    assert result.returned == (), "已并入历史的输入不得归还（防重复发送）"
    assert inbox.outcome(item.input_id) is DeliveryOutcome.MERGED_IN_TURN
    with pytest.raises(ValueError, match="终态"):
        inbox.mark(item.input_id, DeliveryOutcome.RETURNED_TO_USER)


def test_follow_up_never_enters_current_turn() -> None:
    inbox = InputInbox()
    inbox.enqueue(InputIntent.FOLLOW_UP, text="下一轮再做")
    assert inbox.pending(InputIntent.STEERING) == ()
    scheduled = inbox.mark_follow_up_scheduled()
    assert [item.text for item in scheduled] == ["下一轮再做"]


def test_semantic_ambiguity_is_rejected_explicitly() -> None:
    inbox = InputInbox()
    with pytest.raises(ValueError):
        inbox.enqueue("later", text="语义不明")  # 不在两种意图里


def test_pending_confirmation_after_failed_or_cancelled_turn() -> None:
    inbox = InputInbox()
    item = inbox.enqueue(InputIntent.FOLLOW_UP, text="失败后待确认")
    pending = inbox.mark_pending_confirmation()
    assert [entry.input_id for entry in pending] == [item.input_id]
    assert inbox.outcome(item.input_id) is DeliveryOutcome.PENDING_CONFIRMATION
    # 用户确认后转为"下一轮"
    inbox.mark(item.input_id, DeliveryOutcome.SCHEDULED_NEXT_TURN)
    assert inbox.outcome(item.input_id) in TERMINAL_OUTCOMES


def test_terminal_outcomes_are_immutable() -> None:
    inbox = InputInbox()
    item = inbox.enqueue(InputIntent.STEERING, text="x")
    inbox.mark(item.input_id, DeliveryOutcome.MERGED_IN_TURN)
    assert inbox.mark(item.input_id, DeliveryOutcome.MERGED_IN_TURN) is False
    with pytest.raises(ValueError):
        inbox.mark(item.input_id, DeliveryOutcome.FAILED_VISIBLE)
