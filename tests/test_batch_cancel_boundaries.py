"""批内取消边界与中断目标唯一性（US4）。

守护两件事：

1. 一个只读工具失败/被取消，不能顺手把同一批里独立的写工具判死或跳过；
2. 并行动作在飞时，"中断当前动作"必须拒绝歧义而不是猜错目标。
"""

from __future__ import annotations

import asyncio
from typing import Dict, List

from krelcode.decision.agent.turn.tool.streaming_tools import StreamingToolExecutor
from krelcode.decision.agent.turn.entry.steering_control import _resolve_action_target
from krelcode.contracts.tool import ToolDescriptor
from krelcode.contracts.tool_execution import ActionResultStatus, ToolExecutionResult
from krelcode.core.messages import ToolCall


class _Pool:
    """最小工具池替身：只回答"是否只读"。"""

    def __init__(self, read_only: Dict[str, bool]) -> None:
        self._read_only = read_only

    def descriptor(self, name: str) -> ToolDescriptor:
        return ToolDescriptor(read_only=self._read_only.get(name, False))


def test_cancelled_reader_does_not_kill_independent_write() -> None:
    started: List[str] = []

    async def runner(tool_call: ToolCall) -> ToolExecutionResult:
        started.append(tool_call.name)
        if tool_call.name == "read_a":
            await asyncio.sleep(0.01)
            raise RuntimeError("boom")
        if tool_call.name == "read_b":
            raise asyncio.CancelledError()
        return ToolExecutionResult(
            content=f"done:{tool_call.name}",
            status=ActionResultStatus.SUCCESS,
        )

    pool = _Pool({"read_a": True, "read_b": True, "write_c": False})
    executor = StreamingToolExecutor(pool, runner)  # type: ignore[arg-type]

    async def run() -> List[ToolExecutionResult]:
        executor.register_final([
            ToolCall(id="1", name="read_a", arguments={}),
            ToolCall(id="2", name="read_b", arguments={}),
            ToolCall(id="3", name="write_c", arguments={}),
        ])
        return await executor.wait_results(3)

    results = asyncio.run(run())

    assert results[0].is_error is True, "失败的只读调用如实报错"
    assert results[1].is_error is True
    assert results[1].diagnostics["error_kind"] == "not_executed", (
        "被取消要记成'未执行'，模型才知道可以安全重试")
    assert results[1].status is ActionResultStatus.UNKNOWN
    assert results[2].content == "done:write_c", (
        "独立的写调用不能被同批失败/取消带走")
    assert "write_c" in started


def test_write_still_runs_after_cancelled_reader() -> None:
    order: List[str] = []

    async def runner(tool_call: ToolCall) -> ToolExecutionResult:
        order.append(tool_call.name)
        if tool_call.name == "read":
            raise asyncio.CancelledError()
        return ToolExecutionResult(content="ok", status=ActionResultStatus.SUCCESS)

    pool = _Pool({"read": True, "write": False})
    executor = StreamingToolExecutor(pool, runner)  # type: ignore[arg-type]

    async def run() -> List[ToolExecutionResult]:
        executor.register_final([
            ToolCall(id="1", name="read", arguments={}),
            ToolCall(id="2", name="write", arguments={}),
        ])
        return await executor.wait_results(2)

    results = asyncio.run(run())

    assert order == ["read", "write"], "写调用必须仍然被调度"
    assert results[0].diagnostics["error_kind"] == "not_executed"
    assert results[1].content == "ok"


def test_interrupt_target_is_explicit_when_ambiguous() -> None:
    class _Runtime:
        active_action_ids = ("action-a", "action-b")
        current_action_id = "action-b"

    try:
        _resolve_action_target(_Runtime(), "")
    except ValueError as exc:
        assert "不唯一" in str(exc)
        assert "action-a" in str(exc)
    else:  # pragma: no cover - 明确失败比静默猜错好
        raise AssertionError("多动作在飞时必须拒绝歧义")

    assert _resolve_action_target(_Runtime(), "action-a") == "action-a"


def test_interrupt_target_falls_back_to_current_action() -> None:
    class _Runtime:
        active_action_ids = ("only-action",)
        current_action_id = "only-action"

    assert _resolve_action_target(_Runtime(), "") == "only-action"

    class _Legacy:
        current_action_id = "legacy-action"

    assert _resolve_action_target(_Legacy(), "") == "legacy-action"
