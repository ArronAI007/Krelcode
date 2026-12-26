"""Provider finish_reason 终态策略：截断、协议不一致、安全终止。"""

import asyncio
from pathlib import Path

import pytest

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.replay.loop_state import AgentLoopTerminated
from krelcode.core.events import ErrorOccurred
from krelcode.core.messages import Message, ToolCall
from krelcode.decision.llm.base import FINISH_LENGTH, FINISH_TOOLS, ProviderCapabilities, StreamFinished, TextDelta, ToolCallReady
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.contracts.tool import ToolResult
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry


class FinishProvider:
    name = "finish-test"
    model = "test"
    capabilities = ProviderCapabilities(supports_tools=True, supports_streaming=True)

    def __init__(self, events):
        self.events = events

    async def stream(self, messages, tools=None):
        for event in self.events:
            yield event


class SequenceFinishProvider:
    name = "finish-test"
    model = "test"
    capabilities = ProviderCapabilities(
        supports_tools=True, supports_streaming=True)

    def __init__(self, batches):
        self.batches = list(batches)
        self.calls = 0

    async def stream(self, messages, tools=None):
        batch = self.batches[min(self.calls, len(self.batches) - 1)]
        self.calls += 1
        for event in batch:
            yield event


def make_loop(events, tools=None):
    return make_loop_with_provider(FinishProvider(events), tools=tools)


def make_loop_with_provider(provider, tools=None):
    return AgentLoop(
        llm=provider,
        registry=ToolRegistry(tools or []),
        tool_context=ToolContext(
            workspace_root=Path("."), sandbox_enabled=False),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )


def test_length_finish_is_visible_failure_not_success():
    loop = make_loop([
        TextDelta("半句"),
        StreamFinished(Message.assistant("半句"), FINISH_LENGTH),
    ])
    with pytest.raises(AgentLoopTerminated) as caught:
        asyncio.run(loop.run("long answer"))
    reply = str(caught.value)

    assert "输出长度上限" in reply
    assert "max_tokens" in reply
    assert reply in (loop.history[-1].content or "")


def test_finish_tools_without_calls_is_protocol_failure():
    loop = make_loop([
        StreamFinished(Message.assistant("no call"), FINISH_TOOLS),
    ])
    with pytest.raises(AgentLoopTerminated) as caught:
        asyncio.run(loop.run("tool call"))
    reply = str(caught.value)

    assert "协议不一致" in reply
    assert reply in (loop.history[-1].content or "")


def test_unknown_or_safety_finish_reason_is_not_silent():
    loop = make_loop([
        StreamFinished(Message.assistant("blocked"), "safety"),
    ])
    with pytest.raises(AgentLoopTerminated) as caught:
        asyncio.run(loop.run("unsafe"))
    reply = str(caught.value)

    assert "非正常原因" in reply
    assert "safety" in reply


class EchoTool:
    name = "echo"
    description = "echo"
    parameters = {
        "type": "object",
        "properties": {"value": {"type": "string"}},
        "required": ["value"],
    }

    async def execute(self, args, ctx):
        return ToolResult(content=args["value"])


def test_length_with_tool_call_keeps_history_paired_and_reports_failure():
    call = ToolCall("c1", "echo", {"value": "ok"})
    loop = make_loop([
        ToolCallReady(0, call),
        StreamFinished(
            Message.assistant(tool_calls=[call]),
            FINISH_LENGTH,
        ),
    ], tools=[EchoTool()])

    with pytest.raises(AgentLoopTerminated) as caught:
        asyncio.run(loop.run("run tool"))
    reply = str(caught.value)
    assert "输出长度上限" in reply
    assert [message.role for message in loop.history] == [
        "system", "user", "assistant", "tool", "assistant"]
    assert reply in (loop.history[-1].content or "")
    assert loop.history[3].content == "ok"


def test_length_retry_discards_truncated_assistant_message():
    provider = SequenceFinishProvider([
        [StreamFinished(Message.assistant("半句"), FINISH_LENGTH)],
        [StreamFinished(Message.assistant("完整回答"), "stop")],
    ])
    loop = make_loop_with_provider(provider)

    assert asyncio.run(loop.run("请回答")) == "完整回答"
    assert provider.calls == 2
    assert [message.role for message in loop.history] == [
        "system", "user", "assistant"]
    assert loop.history[-1].content == "完整回答"
    assert all(
        "半句" not in (message.content or "")
        for message in loop.history
    )
