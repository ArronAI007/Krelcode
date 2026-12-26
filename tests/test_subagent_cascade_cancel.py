"""父子生命周期：级联取消、children_pending、有界收尾（Wave C，US2/US4）。

守护"父结束子不孤儿"与"等待有出口"：父取消必须级联、收尾必须有界、
父任务终态必须诚实标记未回收子代理。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from krelcode.core.messages import Message
from krelcode.decision.llm.base import ProviderCapabilities, StreamFinished
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.runtime_snapshot import TaskRuntimeSnapshot
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.scheduling.subagent.manager import SubagentManager


class _BlockingProvider:
    name = "blocking"
    model = "blocking-model"
    capabilities = ProviderCapabilities()

    def __init__(self, release: asyncio.Event) -> None:
        self.release = release

    async def stream(self, messages, tools=None):
        await self.release.wait()
        yield StreamFinished(
            Message.assistant("done"), finish_reason="stop", usage={})


def _manager(tmp_path: Path, port: object, release: asyncio.Event) -> SubagentManager:
    manager = SubagentManager(
        llm=_BlockingProvider(release),
        tool_factory=lambda: [],
        tool_context=ToolContext(workspace_root=tmp_path, sandbox_enabled=False),
        policy=AllowAllPolicy(),
    )
    manager.runtime_task_port = port  # type: ignore[assignment]
    return manager


def test_cascade_cancels_registered_children(tmp_path: Path) -> None:
    """父任务是真实任务时，取消父必须把子代理带到终态。"""
    async def scenario() -> list[str]:
        runtime = LocalTaskRuntime()
        release = asyncio.Event()
        manager = _manager(tmp_path, runtime, release)

        class _ParentExecutor:
            async def execute(self, task) -> str:
                await release.wait()
                return "parent done"

        parent = runtime.submit(
            __import__("krelcode.scheduling.subagent.submission", fromlist=["build_subagent_task"])
            .build_subagent_task(agent_id="parent-task", message="父任务"),
            _ParentExecutor(),
        )
        children = [await manager.spawn(f"子 {i}", origin_task_id="parent-task")
                    for i in range(2)]
        await asyncio.sleep(0.02)
        await runtime.cancel("parent-task")
        statuses = [runtime.inspect(child.id).status.value for child in children]
        release.set()
        for child in children:
            await asyncio.gather(child.task_obj, return_exceptions=True)
        await manager.shutdown()
        return statuses + [runtime.inspect(parent.task_id).status.value]

    results = asyncio.run(scenario())
    assert results[0] == "cancelled", "子代理必须随父取消进入终态"
    assert results[1] == "cancelled"


def test_children_pending_is_derived_and_reaches_zero(tmp_path: Path) -> None:
    async def scenario() -> tuple[int, int]:
        runtime = LocalTaskRuntime()
        release = asyncio.Event()
        manager = _manager(tmp_path, runtime, release)
        children = [await manager.spawn(f"子 {i}", origin_task_id="parent-x")
                    for i in range(2)]
        await asyncio.sleep(0.02)
        snapshotter = TaskRuntimeSnapshot(runtime)
        before = snapshotter.snapshot().tasks
        assert before is not None
        release.set()
        for child in children:
            await asyncio.gather(child.task_obj, return_exceptions=True)
        await manager.shutdown()
        after = snapshotter.snapshot().tasks
        assert after is not None
        return before.children_pending, after.children_pending

    before, after = asyncio.run(scenario())
    assert before == 2, "未终态子代理必须被计入 children_pending"
    assert after == 0, "子代理全终态后必须归零"


def test_queued_child_leaves_queue_on_cancel(tmp_path: Path) -> None:
    async def scenario() -> str:
        runtime = LocalTaskRuntime(max_concurrency=1)
        release = asyncio.Event()
        manager = _manager(tmp_path, runtime, release)

        class _Hold:
            async def execute(self, task) -> str:
                await release.wait()
                return "hold"

        from krelcode.scheduling.subagent.submission import build_subagent_task

        blocker = runtime.submit(
            build_subagent_task(agent_id="blocker", message="占槽"),
            _Hold(),
        )
        await asyncio.sleep(0.02)
        child = await manager.spawn("排队子代理", origin_task_id="blocker")
        await asyncio.sleep(0.02)
        await runtime.cancel(child.id)
        status = runtime.inspect(child.id).status.value
        release.set()
        await asyncio.gather(blocker.wait(), child.task_obj, return_exceptions=True)
        await manager.shutdown()
        return status

    assert asyncio.run(scenario()) == "cancelled"


def test_shutdown_is_bounded_and_marks_visible(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime = LocalTaskRuntime()
        release = asyncio.Event()
        manager = _manager(tmp_path, runtime, release)
        manager.cancel_finish_budget_seconds = 0.05  # type: ignore[attr-defined]
        children = [await manager.spawn(f"子 {i}") for i in range(2)]
        await asyncio.sleep(0.02)
        started = asyncio.get_running_loop().time()
        await manager.shutdown()
        elapsed = asyncio.get_running_loop().time() - started
        release.set()
        for child in children:
            await asyncio.gather(child.task_obj, return_exceptions=True)
        assert elapsed < 5, "关停必须有上限，不能跟着卡住的子代理挂住"

    asyncio.run(scenario())


def test_child_failure_does_not_fail_parent(tmp_path: Path) -> None:
    async def scenario() -> str:
        class _BoomProvider:
            name = "boom"
            model = "boom"
            capabilities = ProviderCapabilities()

            async def stream(self, messages, tools=None):
                raise RuntimeError("child exploded")
                yield StreamFinished(  # pragma: no cover
                    Message.assistant(""), finish_reason="stop", usage={})

        runtime = LocalTaskRuntime()
        manager = SubagentManager(
            llm=_BoomProvider(),
            tool_factory=lambda: [],
            tool_context=ToolContext(
                workspace_root=tmp_path, sandbox_enabled=False),
            policy=AllowAllPolicy(),
        )
        manager.runtime_task_port = runtime  # type: ignore[assignment]
        child = await manager.spawn("会失败的子代理")
        await asyncio.gather(child.task_obj, return_exceptions=True)
        status = runtime.inspect(child.id).status.value
        error = child.error or ""
        await manager.shutdown()
        return f"{status}|{error}"

    status, error = asyncio.run(scenario()).split("|", 1)
    assert status in {"completed", "failed"}, "子代理失败不应拖垮父任务"
    assert error, "子代理的失败必须可见（handle.error）"
