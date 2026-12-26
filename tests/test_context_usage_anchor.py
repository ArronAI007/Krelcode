"""Context token estimation is calibrated by real provider usage."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from krelcode.decision.agent.context.context_usage import build_context_usage_snapshot
from krelcode.decision.agent.prompts import build_system_prompt
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.replay.loop_state import AgentLoopTerminated
from krelcode.contracts.loop import LoopTerminationReason
from krelcode.contracts.tool import ToolResult
from krelcode.core.events import EventBus
from krelcode.core.errors import LLMHTTPError
from krelcode.core.messages import Message
from krelcode.decision.llm.base import FINISH_STOP, LLMProvider, ProviderCapabilities, StreamFinished, TextDelta
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry


def test_usage_ratio_scales_heuristic_estimate() -> None:
    messages = [Message.user("hello " * 100)]

    baseline = build_context_usage_snapshot(messages, turn_id="t", step=1)
    anchored = build_context_usage_snapshot(
        messages, turn_id="t", step=1, usage_ratio=1.5)

    assert anchored.estimated_input_tokens >= baseline.estimated_input_tokens
    assert anchored.estimated_input_tokens == int(
        baseline.estimated_input_tokens * 1.5)


class _LengthProvider:
    name = "length-provider"
    model = "length-model"
    capabilities = ProviderCapabilities(supports_tools=True)

    def __init__(self, always: bool = False) -> None:
        self.calls = 0
        self.always = always

    async def stream(self, messages, tools=None, **kwargs):
        self.calls += 1
        if self.calls == 1 or self.always:
            yield TextDelta("truncated")
            yield StreamFinished(
                Message.assistant("truncated"),
                finish_reason="length",
                usage={"input_tokens": 500, "output_tokens": 10,
                       "total_tokens": 510},
            )
            return
        yield TextDelta("recovered")
        yield StreamFinished(
            Message.assistant("recovered"),
            finish_reason=FINISH_STOP,
            usage={"input_tokens": 100, "output_tokens": 5,
                   "total_tokens": 105},
        )


def _loop(tmp_path: Path, provider: LLMProvider) -> AgentLoop:
    return AgentLoop(
        llm=provider,
        registry=ToolRegistry([]),
        tool_context=ToolContext(workspace_root=tmp_path),
        policy=AllowAllPolicy(),
        bus=EventBus(),
        system_prompt=build_system_prompt(),
    )


def test_length_recovery_compacts_then_retries_once(tmp_path: Path) -> None:
    provider = _LengthProvider()

    loop = _loop(tmp_path, provider)
    reply = asyncio.run(loop.run("写一段很长的回答"))

    assert reply == "recovered"
    assert provider.calls == 2
    # provider usage 成为下一次估算的锚点，ratio 被夹到 [0.5, 2.0]
    assert 0.5 <= loop.context_coordinator.usage_ratio <= 2.0


def test_repeated_length_fails_after_single_retry(tmp_path: Path) -> None:
    provider = _LengthProvider(always=True)
    loop = _loop(tmp_path, provider)

    with pytest.raises(AgentLoopTerminated) as caught:
        asyncio.run(loop.run("永远写不完"))

    assert caught.value.termination.reason is LoopTerminationReason.PROTOCOL_ERROR
    assert provider.calls == 2


class _OverflowProvider:
    name = "overflow-provider"
    model = "overflow-model"
    capabilities = ProviderCapabilities(supports_tools=True)

    def __init__(self, always: bool = False) -> None:
        self.calls = 0
        self.always = always

    async def stream(self, messages, tools=None, **kwargs):
        self.calls += 1
        if self.calls == 1 or self.always:
            raise LLMHTTPError(400, "context length exceeded")
        yield TextDelta("recovered")
        yield StreamFinished(
            Message.assistant("recovered"),
            finish_reason=FINISH_STOP,
            usage={"input_tokens": 100, "output_tokens": 5,
                   "total_tokens": 105},
        )


def test_context_overflow_compacts_then_retries_once(tmp_path: Path) -> None:
    provider = _OverflowProvider()
    loop = _loop(tmp_path, provider)

    assert asyncio.run(loop.run("继续")) == "recovered"
    assert provider.calls == 2


def test_repeated_context_overflow_fails_after_single_retry(
    tmp_path: Path,
) -> None:
    provider = _OverflowProvider(always=True)
    loop = _loop(tmp_path, provider)

    with pytest.raises(LLMHTTPError):
        asyncio.run(loop.run("继续"))
    assert provider.calls == 2
