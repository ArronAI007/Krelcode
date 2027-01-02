"""Per-tool hard timeout enforcement and side-effect phase classification."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Mapping

from krelcode.contracts.tool import (
    SideEffectKind,
    ToolContext,
    ToolDescriptor,
    ToolResult,
    ToolSideEffectContract,
)
from krelcode.contracts.tool_execution import ActionResultStatus, ToolIntent
from krelcode.core.events import ToolCallCompleted
from krelcode.core.messages import Message, ToolCall
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.tools.registry import ToolRegistry
from krelcode.execution.tools.runtime.execution import LocalToolRuntime


class _Resolver:
    def __init__(self, tool: object) -> None:
        self.tool = tool

    def get_tool(self, name: str) -> object | None:
        if getattr(self.tool, "name", "") == name:
            return self.tool
        return None


class _SlowReadTool:
    name = "slow_read"
    description = "slow read-only tool"
    parameters = {"type": "object", "properties": {}}
    read_only = True
    timeout_seconds = 0.02

    def __init__(self, delay: float = 0.2) -> None:
        self.delay = delay
        self.calls = 0

    async def execute(self, args: Mapping[str, object], ctx: ToolContext) -> ToolResult:
        self.calls += 1
        await asyncio.sleep(self.delay)
        return ToolResult(content="completed")


class _SlowSideEffectTool:
    name = "slow_effect"
    description = "slow process side effect"
    parameters = {"type": "object", "properties": {}}
    read_only = False
    timeout_seconds = 0.02
    side_effect_contract = ToolSideEffectContract(
        kind=SideEffectKind.PROCESS,
        replay_safe=False,
        idempotent=False,
        compensation="stop process if possible",
        compensation_tool="request_human_compensation",
        compensation_idempotent=True,
    )

    def __init__(self, delay: float = 0.2) -> None:
        self.delay = delay
        self.calls = 0

    async def execute(self, args: Mapping[str, object], ctx: ToolContext) -> ToolResult:
        self.calls += 1
        await asyncio.sleep(self.delay)
        return ToolResult(content="completed")


class _InnerTimeoutTool:
    name = "inner_timeout"
    description = "raises TimeoutError internally"
    parameters = {"type": "object", "properties": {}}
    read_only = True
    timeout_seconds = 1.0

    async def execute(self, args: Mapping[str, object], ctx: ToolContext) -> ToolResult:
        raise TimeoutError("inner timeout")


def _intent(tool: object) -> ToolIntent:
    descriptor = ToolDescriptor.from_tool(tool)
    return ToolIntent(
        call=ToolCall("call-1", str(getattr(tool, "name", "")), {}),
        descriptor=descriptor,
        parameters=getattr(tool, "parameters", {}),
        context=ToolContext(workspace_root=Path("."), sandbox_enabled=False),
    )


def test_readonly_static_tool_timeout_is_before_side_effect_and_retryable() -> None:
    tool = _SlowReadTool()
    runtime = LocalToolRuntime(_Resolver(tool))
    result = asyncio.run(runtime.execute(_intent(tool)))
    assert result.is_error is True
    assert result.status is ActionResultStatus.FAILURE
    assert result.retryable is True
    assert result.side_effect_observed is False
    assert result.diagnostics["error_kind"] == "tool_timeout"
    assert result.diagnostics["timeout_phase"] == "before_side_effect"
    assert result.diagnostics["timeout_seconds"] == 0.02
    assert result.diagnostics["side_effect_state"] == "none"
    assert "超时" in result.content
    assert tool.calls == 1


def test_side_effect_tool_timeout_is_unknown_and_not_retryable() -> None:
    tool = _SlowSideEffectTool()
    runtime = LocalToolRuntime(_Resolver(tool))
    result = asyncio.run(runtime.execute(_intent(tool)))
    assert result.is_error is True
    assert result.status is ActionResultStatus.UNKNOWN
    assert result.retryable is False
    assert result.side_effect_observed is False
    assert result.diagnostics["error_kind"] == "tool_timeout"
    assert result.diagnostics["timeout_phase"] == "after_or_unknown"
    assert result.diagnostics["side_effect_state"] == "unknown"
    assert result.diagnostics["retryable"] is False
    assert tool.calls == 1


def test_inner_timeout_error_is_not_misclassified_as_wrapper_timeout() -> None:
    tool = _InnerTimeoutTool()
    runtime = LocalToolRuntime(_Resolver(tool))
    result = asyncio.run(runtime.execute(_intent(tool)))
    assert result.is_error is True
    assert result.diagnostics["error_kind"] == "runtime_exception"
    assert result.diagnostics["exception_type"] == "TimeoutError"
    assert "tool_timeout" not in str(result.diagnostics.get("error_kind"))


def _run_loop(tmp_path: Path, tool: object) -> tuple[AgentLoop, list[ToolCallCompleted]]:
    completed: list[ToolCallCompleted] = []
    loop = AgentLoop(
        llm=MockProvider(scripted=[
            Message.assistant(tool_calls=[ToolCall("call-1", str(getattr(tool, "name", "")), {})]),
            "done",
        ]),
        registry=ToolRegistry([tool]),
        tool_context=ToolContext(workspace_root=tmp_path, sandbox_enabled=False),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    loop.bus.subscribe(
        lambda event: completed.append(event) if isinstance(event, ToolCallCompleted) else None)
    assert asyncio.run(loop.run("go")) == "done"
    return loop, completed


def test_l1_retries_readonly_tool_timeout_once_and_exposes_diagnostics(tmp_path: Path) -> None:
    tool = _SlowReadTool(delay=0.2)
    loop, completed = _run_loop(tmp_path, tool)
    assert tool.calls == 2
    assert completed
    diagnostics = completed[-1].diagnostics
    assert diagnostics["error_kind"] == "tool_timeout"
    assert diagnostics["timeout_phase"] == "before_side_effect"
    assert diagnostics["l1_retry_attempts"] == 2
    assert diagnostics["l1_retry_limit"] == 2
    tool_messages = [message for message in loop.history if message.role == "tool"]
    assert tool_messages and tool_messages[-1].tool_is_error
    assert "超时" in (tool_messages[-1].content or "")


def test_l1_does_not_retry_side_effect_tool_timeout(tmp_path: Path) -> None:
    tool = _SlowSideEffectTool(delay=0.2)
    loop, completed = _run_loop(tmp_path, tool)
    assert tool.calls == 1
    assert completed
    diagnostics = completed[-1].diagnostics
    assert diagnostics["error_kind"] == "tool_timeout"
    assert diagnostics["timeout_phase"] == "after_or_unknown"
    assert diagnostics["retryable"] is False
    assert "l1_retry_attempts" in diagnostics
    assert diagnostics["l1_retry_attempts"] == 1
    tool_messages = [message for message in loop.history if message.role == "tool"]
    assert tool_messages and tool_messages[-1].tool_is_error
    assert "超时" in (tool_messages[-1].content or "")
