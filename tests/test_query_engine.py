"""QueryEngine：turn 身份、事件顺序、异常和取消传播。"""

import asyncio
from pathlib import Path

import pytest

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.query import QueryEngine
from krelcode.core.errors import LLMError
from krelcode.core.events import (
    LLMStreamDelta,
    RunCancelled,
    RunFailed,
    RunFinished,
    RunStarted,
)
from krelcode.core.messages import Message
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.decision.llm.base import StreamFinished, TextDelta
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry


def make_loop(provider, tmp_path):
    return AgentLoop(
        llm=provider,
        registry=ToolRegistry(),
        tool_context=ToolContext(workspace_root=tmp_path, sandbox_enabled=False),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )


def test_query_engine_emits_ordered_envelopes_and_result(tmp_path):
    loop = make_loop(MockProvider(scripted=["完成"]), tmp_path)
    engine = QueryEngine(loop)

    async def go():
        session = engine.start("执行")
        events = [item async for item in session.events]
        return session, events, await session.wait()

    session, events, result = asyncio.run(go())

    assert result == "完成"
    assert session.turn_id == "turn-1"
    assert [item.sequence for item in events] == list(range(len(events)))
    assert all(item.turn_id == "turn-1" for item in events)
    assert isinstance(events[0].event, RunStarted)
    assert isinstance(events[-1].event, RunFinished)
    assert events[-1].event.final_text == "完成"


def test_query_engine_propagates_provider_errors(tmp_path):
    class BoomProvider(MockProvider):
        async def stream(self, messages, tools=None):
            raise LLMError("boom")
            yield  # pragma: no cover

    loop = make_loop(BoomProvider(), tmp_path)

    async def go():
        session = QueryEngine(loop).start("失败")
        with pytest.raises(LLMError, match="boom"):
            async for _ in session.events:
                pass

    asyncio.run(go())


def test_query_engine_cancel_emits_run_cancelled(tmp_path):
    class SlowProvider(MockProvider):
        async def stream(self, messages, tools=None):
            await asyncio.sleep(10)
            yield  # pragma: no cover

    loop = make_loop(SlowProvider(), tmp_path)

    async def go():
        session = QueryEngine(loop).start("停止")
        consumed = []

        async def collect():
            async for item in session.events:
                consumed.append(item.event)

        task = asyncio.create_task(collect())
        await asyncio.sleep(0.02)
        await session.cancel()
        await task
        return consumed

    events = asyncio.run(go())

    assert any(isinstance(event, RunCancelled) for event in events)


def test_query_engine_degrades_instead_of_stalling_on_slow_consumer(tmp_path):
    """消费者停读时：可重建事件被丢弃+计数，不可重建事件一条不丢。

    契约变更（见 docs/request-lifecycle.md §4 与 CONFIG.md §7.0.1）：
    过去是"有界队列对 provider 施加背压"（会把 turn 卡住），现在改为按分类降级：
    流式增量可丢，终态/动作事件永不丢。旧断言 `provider.emitted < 80` 编码的是
    被替换掉的策略，因此这里改为断言新契约。
    """
    class BurstProvider(MockProvider):
        def __init__(self):
            super().__init__()
            self.emitted = 0

        async def stream(self, messages, tools=None):
            text = ""
            for index in range(80):
                self.emitted += 1
                chunk = str(index % 10)
                text += chunk
                yield TextDelta(chunk)
            yield StreamFinished(
                message=Message.assistant(text),
                finish_reason="stop",
                usage={},
            )

    provider = BurstProvider()
    loop = make_loop(provider, tmp_path)

    engine = QueryEngine(loop, queue_size=2)

    async def go():
        session = engine.start("突发输出")
        stream = session.events
        first = await anext(stream)
        # renderer 停顿时 provider 不被卡死：可重建的增量被丢弃而不是背压穿透。
        for _ in range(200):
            if provider.emitted >= 80:
                break
            await asyncio.sleep(0.01)
        assert provider.emitted == 80
        assert (
            engine.degradation.dropped_count > 0
            or engine.degradation.mode == "detached"
        ), "消费者停读时必须降级（丢弃可重建事件或切 detached）"
        rest = [item async for item in stream]
        return first, [first, *rest], await session.wait()

    first, events, result = asyncio.run(go())
    assert isinstance(first.event, RunStarted)
    assert result == "0123456789" * 8
    assert [item.sequence for item in events] == sorted(
        item.sequence for item in events), "序号必须单调"
    assert isinstance(events[-1].event, RunFinished), "终态事件不可丢"


def test_query_engine_drains_events_before_propagating_error(tmp_path):
    class PartialBoomProvider(MockProvider):
        async def stream(self, messages, tools=None):
            yield TextDelta("已输出")
            raise LLMError("after partial")

    loop = make_loop(PartialBoomProvider(), tmp_path)

    async def go():
        session = QueryEngine(loop, queue_size=2).start("部分输出")
        consumed = []
        with pytest.raises(LLMError, match="after partial"):
            async for item in session.events:
                consumed.append(item.event)
        return consumed

    consumed = asyncio.run(go())
    assert consumed[0] == RunStarted("部分输出", turn_id="turn-1")
    assert any(
        isinstance(event, LLMStreamDelta) and event.text == "已输出"
        for event in consumed
    )
    assert isinstance(consumed[-1], RunFailed)
