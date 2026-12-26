"""子代理经运行时提交（Wave A / US1，见 quickstart.md §1）。

守护"一条执行路径"：spawn 必须提交为 RuntimeTask（task_id == agent_id、
parent_task_id 落库），没有端口时才回落旧路径。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import List

import pytest

from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.core.messages import Message
from krelcode.decision.llm.base import ProviderCapabilities, StreamFinished
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.scheduling.subagent.manager import SubagentManager
from krelcode.scheduling.subagent.submission import build_subagent_task


class _DoneProvider:
    name = "done"
    model = "done-model"
    capabilities = ProviderCapabilities()

    async def stream(self, messages, tools=None):
        yield StreamFinished(
            Message.assistant("done"),
            finish_reason="stop",
            usage={},
        )


def _manager(tmp_path: Path, *, port: object | None = None) -> SubagentManager:
    manager = SubagentManager(
        llm=_DoneProvider(),
        tool_factory=lambda: [],
        tool_context=ToolContext(
            workspace_root=tmp_path, sandbox_enabled=False),
        policy=AllowAllPolicy(),
    )
    if port is not None:
        manager.runtime_task_port = port  # type: ignore[assignment]
    return manager


def test_build_subagent_task_uses_agent_id_and_parent() -> None:
    task = build_subagent_task(
        agent_id="agent-7",
        message="调研",
        parent_task_id="task-parent",
        definition="researcher",
        delegation_id="deleg-1",
    )
    assert task.task_id == "agent-7"
    assert task.parent_task_id == "task-parent"
    assert task.metadata["subagent"] is True
    assert task.metadata["definition"] == "researcher"
    with pytest.raises(ValueError, match="agent_id"):
        build_subagent_task(agent_id="", message="x")


def test_spawn_submits_runtime_task(tmp_path: Path) -> None:
    async def scenario() -> tuple[str, bool, str]:
        runtime = LocalTaskRuntime()
        manager = _manager(tmp_path, port=runtime)
        handle = await manager.spawn("调研 A")
        state = runtime.inspect(handle.id)
        await manager.wait(handle.id, timeout=5)
        return handle.id, handle.orchestrated, state.parent_task_id

    agent_id, orchestrated, parent = asyncio.run(scenario())
    assert orchestrated is True
    assert parent == "", "顶层子代理没有父任务 id"


def test_child_carries_parent_task_id(tmp_path: Path) -> None:
    async def scenario() -> str:
        runtime = LocalTaskRuntime()
        manager = _manager(tmp_path, port=runtime)
        handle = await manager.spawn("调研 B", origin_task_id="task-parent")
        state = runtime.inspect(handle.id)
        await manager.wait(handle.id, timeout=5)
        return state.parent_task_id

    assert asyncio.run(scenario()) == "task-parent"


def test_without_port_falls_back_to_bare_task(tmp_path: Path) -> None:
    async def scenario() -> tuple[bool, str]:
        manager = _manager(tmp_path)
        handle = await manager.spawn("调研 C")
        await manager.wait(handle.id, timeout=5)
        return handle.orchestrated, handle.runtime_task_id

    orchestrated, runtime_task_id = asyncio.run(scenario())
    assert orchestrated is False, "无端口时必须回落旧路径（SDK/单测场景）"
    assert runtime_task_id == ""


def test_queueing_is_memory_only(tmp_path: Path) -> None:
    """提交路径不得做 IO：submitted 之后立刻能读到任务状态。"""
    async def scenario() -> str:
        runtime = LocalTaskRuntime()
        manager = _manager(tmp_path, port=runtime)
        handle = await manager.spawn("调研 D")
        status = runtime.inspect(handle.id).status.value
        await manager.wait(handle.id, timeout=5)
        return status

    assert asyncio.run(scenario()) in {"queued", "running", "completed"}


def test_duplicate_task_id_is_idempotent(tmp_path: Path) -> None:
    """同一 task_id 重复提交返回既有句柄，不会起第二个执行者。"""
    class _CountingExecutor(RuntimeTaskExecutorPort):
        def __init__(self) -> None:
            self.calls = 0

        async def execute(self, task: RuntimeTask) -> str:
            self.calls += 1
            await asyncio.sleep(0.01)
            return "ok"

    async def scenario() -> int:
        runtime = LocalTaskRuntime()
        executor = _CountingExecutor()
        task = build_subagent_task(agent_id="agent-x", message="m")
        first = runtime.submit(task, executor)
        second = runtime.submit(task, executor)
        assert first.task_id == second.task_id
        await first.wait()
        return executor.calls

    assert asyncio.run(scenario()) == 1
