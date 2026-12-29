"""L1 tool retry: only transient failures of pure read-only tools replay."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.contracts.tool import ToolResult
from krelcode.core.messages import Message, ToolCall
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry


class _FlakyTimeoutTool:
    name = "flaky_timeout"
    description = "flaky read-only tool"
    parameters = {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    }
    read_only = True

    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, args, ctx):
        self.calls += 1
        if self.calls == 1:
            raise TimeoutError("temporary network timeout")
        return ToolResult(content=f"ok:{args['text']}")


class _FlakyWriteTool(_FlakyTimeoutTool):
    name = "flaky_write"
    read_only = False


class _DeterministicReadTool(_FlakyTimeoutTool):
    name = "broken_read"

    async def execute(self, args, ctx):
        self.calls += 1
        raise RuntimeError("bad implementation")


def _run_loop(tmp_path: Path, tool, tool_name: str) -> AgentLoop:
    loop = AgentLoop(
        llm=MockProvider(scripted=[
            Message.assistant(tool_calls=[
                ToolCall("call-1", tool_name, {"text": "hi"}),
            ]),
            "done",
        ]),
        registry=ToolRegistry([tool]),
        tool_context=ToolContext(
            workspace_root=tmp_path, sandbox_enabled=False),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    assert asyncio.run(loop.run("go")) == "done"
    return loop


def test_l1_retries_transient_readonly_tool_once(tmp_path: Path) -> None:
    tool = _FlakyTimeoutTool()
    loop = _run_loop(tmp_path, tool, "flaky_timeout")
    assert tool.calls == 2
    tool_messages = [m for m in loop.history if m.role == "tool"]
    assert tool_messages
    assert "ok:hi" in tool_messages[-1].content
    assert not tool_messages[-1].tool_is_error


def test_l1_never_retries_write_tool_on_timeout(tmp_path: Path) -> None:
    tool = _FlakyWriteTool()
    loop = _run_loop(tmp_path, tool, "flaky_write")
    assert tool.calls == 1
    tool_messages = [m for m in loop.history if m.role == "tool"]
    assert tool_messages
    assert tool_messages[-1].tool_is_error
    assert "TimeoutError" in tool_messages[-1].content


def test_l1_never_retries_deterministic_read_error(tmp_path: Path) -> None:
    tool = _DeterministicReadTool()
    loop = _run_loop(tmp_path, tool, "broken_read")
    assert tool.calls == 1
    tool_messages = [m for m in loop.history if m.role == "tool"]
    assert tool_messages
    assert tool_messages[-1].tool_is_error
    assert "RuntimeError" in tool_messages[-1].content
