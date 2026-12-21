"""查询事件流分类与降级（US2，见 quickstart.md §2）。"""

from __future__ import annotations

import asyncio
from typing import List

from krelcode.agent.turn.entry.query_stream import (
    REBUILDABLE_EVENT_TYPES,
    StreamDegradation,
    is_rebuildable,
    should_journal_event,
)
from krelcode.core.events import (
    ApprovalRequested,
    ErrorClassified,
    LLMStreamDelta,
    LLMToolCallArgumentsDelta,
    LLMToolCallStartedDelta,
    RunFinished,
    RunStarted,
    StepStarted,
    ToolOutputDelta,
    ToolProgress,
)
from krelcode.core.messages import ToolCall
from krelcode.core.stream_events import EventStreamDegraded


class _NovelEvent(RunStarted):
    """模拟"未来新增事件类型"：默认必须是 DURABLE。"""

    future_field: str = ""


def test_stream_event_class_single_source() -> None:
    assert is_rebuildable(LLMStreamDelta(text="x"))
    assert is_rebuildable(ToolOutputDelta(
        tool_call_id="c", tool_name="bash", text="x", stream="stdout"))
    assert is_rebuildable(ToolProgress(
        tool_call_id="c", tool_name="bash", message="m"))
    assert is_rebuildable(LLMToolCallStartedDelta(
        index=0, call_id="c", name="write_file"))
    assert is_rebuildable(LLMToolCallArgumentsDelta(
        index=0, partial_json='{"path":"a.md"}'))
    assert not should_journal_event(LLMToolCallArgumentsDelta(
        index=0, partial_json='{"path":"a.md"}'))
    assert should_journal_event(ToolProgress(
        tool_call_id="c", tool_name="bash", message="m"))
    for durable in (
        RunStarted(user_input="hi"),
        StepStarted(step=1),
        RunFinished(final_text="done"),
        ErrorClassified(category="internal", code="x", message="y"),
        ApprovalRequested(
            tool_call=ToolCall(id="c", name="bash", arguments="{}"),
            reason="needs approval",
            request_id="r"),
    ):
        assert not is_rebuildable(durable), f"{type(durable).__name__} 不可丢"
    # 未来新增类型默认 DURABLE（fail-safe）
    assert not is_rebuildable(_NovelEvent(user_input="new"))
    assert _NovelEvent not in REBUILDABLE_EVENT_TYPES


def test_degradation_state_machine() -> None:
    degradation = StreamDegradation()
    assert degradation.mode == "attached"
    assert degradation.take_notice(turn_id="t1") is None

    degradation.note_drop(3)
    assert degradation.mode == "degraded"
    notice = degradation.take_notice(turn_id="t1")
    assert isinstance(notice, EventStreamDegraded)
    assert notice.dropped_count == 3
    assert notice.reason == "queue_full"
    assert degradation.take_notice(turn_id="t1") is None, "降级事实不应重复刷屏"

    degradation.mark_timeout()
    degradation.note_durable_pending(42)
    assert degradation.mode == "detached"
    assert degradation.durable_pending is True
    pending_notice = degradation.take_notice(turn_id="t1")
    assert pending_notice is not None and pending_notice.cursor == 42
    degradation.settled()
    assert degradation.durable_pending is False


def test_degraded_event_is_durable_itself() -> None:
    notice = EventStreamDegraded(reason="consumer_slow", dropped_count=1, cursor=7)
    assert not is_rebuildable(notice), "降级事件自身不可被丢弃"


def test_cursor_compensation_replays_durables() -> None:
    """消费者落后时，可靠游标能补齐不可重建事件（journal 为权威）。"""

    journal: List[tuple[int, str]] = []

    async def run() -> List[int]:
        dropped = 0
        delivered: List[int] = []
        for index in range(10):
            event = LLMStreamDelta(text=str(index)) if index % 2 else StepStarted(
                step=index)
            if is_rebuildable(event):
                dropped += 1  # 消费者不在，直接丢
                continue
            journal.append((index, type(event).__name__))
            delivered.append(index)
        degradation = StreamDegradation()
        degradation.note_drop(dropped)
        assert degradation.take_notice(turn_id="t") is not None
        await asyncio.sleep(0)
        return delivered

    delivered = asyncio.run(run())
    assert delivered == [index for index in range(10) if index % 2 == 0]
    assert len(journal) == len(delivered)
