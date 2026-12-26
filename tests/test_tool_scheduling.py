"""Streaming tool scheduling: write gating and failure result pairing."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from krelcode.decision.agent.turn.tool.action_interrupt import execute_with_action_interrupt
from krelcode.decision.agent.turn.tool.streaming_tools import StreamingToolExecutor
from krelcode.contracts.tool import TurnAbortSignal
from krelcode.contracts.tool_execution import ToolExecutionResult
from krelcode.core.action_context import (
    current_action_id,
    reset_current_action_id,
    set_current_action_id,
)
from krelcode.core.messages import ToolCall


class _Pool:
    def descriptor(self, name: str):
        return SimpleNamespace(read_only=name.startswith("read"))


def run(coro):
    return asyncio.run(coro)


def test_mutating_tool_waits_for_final_stream():
    started: list[str] = []

    async def runner(call: ToolCall) -> ToolExecutionResult:
        started.append(call.name)
        return ToolExecutionResult(content=call.name)

    async def scenario():
        executor = StreamingToolExecutor(_Pool(), runner)
        executor.register(0, ToolCall("w", "write_file", {}))
        executor.register(1, ToolCall("r", "read_file", {}))
        await asyncio.sleep(0)
        assert started == []  # write deferred, later read also waits barrier
        executor.register_final([
            ToolCall("w", "write_file", {}),
            ToolCall("r", "read_file", {}),
        ])
        return await executor.wait_results(2)

    results = run(scenario())
    assert [item.content for item in results] == ["write_file", "read_file"]
    assert started == ["write_file", "read_file"]


def test_one_tool_failure_preserves_completed_results():
    async def runner(call: ToolCall) -> ToolExecutionResult:
        if call.name == "read_bad":
            raise RuntimeError("boom")
        await asyncio.sleep(0)
        return ToolExecutionResult(content="ok")

    async def scenario():
        executor = StreamingToolExecutor(_Pool(), runner)
        executor.register(0, ToolCall("bad", "read_bad", {}))
        executor.register(1, ToolCall("ok", "read_ok", {}))
        executor.register_final([
            ToolCall("bad", "read_bad", {}),
            ToolCall("ok", "read_ok", {}),
        ])
        return await executor.wait_results(2)

    results = run(scenario())
    assert results[0].is_error
    assert results[0].diagnostics["error_kind"] == "scheduler_error"
    assert results[1].content == "ok"


def test_action_context_is_task_local():
    async def worker(value: str, barrier: asyncio.Event) -> str:
        token = set_current_action_id(value)
        try:
            await barrier.wait()
            return current_action_id()
        finally:
            reset_current_action_id(token)

    async def scenario():
        barrier = asyncio.Event()
        first = asyncio.create_task(worker("a", barrier))
        second = asyncio.create_task(worker("b", barrier))
        await asyncio.sleep(0)
        barrier.set()
        return await asyncio.gather(first, second)

    assert run(scenario()) == ["a", "b"]


def test_action_interrupt_cancels_helper_tasks_on_outer_cancel():
    class Host:
        _turn_abort_signal = TurnAbortSignal()

        async def _emit(self, event):
            return None

    async def scenario():
        started = asyncio.Event()
        cleaned = asyncio.Event()

        async def execute() -> ToolExecutionResult:
            started.set()
            try:
                await asyncio.sleep(60)
            finally:
                cleaned.set()
            return ToolExecutionResult(content="never")

        task = asyncio.create_task(execute_with_action_interrupt(
            Host(),
            execute,
            SimpleNamespace(call=ToolCall("c", "tool", {}), runtime=None),
            action_id="action-1",
            source="test",
        ))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cleaned.is_set()

    run(scenario())
