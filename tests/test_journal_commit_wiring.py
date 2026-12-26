"""落盘提交队列与运行时的接线（T014/T015）。

验证三件事：

1. 挂了提交者之后，非关键事件的 state 快照延后写（emit 热路径不等磁盘）；
2. ``flush_journal`` 栅栏之后一定可读（终态/审批/副作用前的保证）；
3. 关键事件（checkpoint 等）仍然当场落盘，写失败在栅栏处 fail-closed。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import List

import pytest

from krelcode.decision.agent.turn.entry.query import _wait_and_flush
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.runtime_state import RuntimeCheckpointRef
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.task_event_commit import JournalWriteError, attach_event_committer


class _IdleExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        await asyncio.sleep(30)
        return task.message


def _make_task(turn_id: str = "turn-1") -> RuntimeTask:
    return RuntimeTask(
        turn_id=turn_id,
        message="inspect",
        application=ApplicationRequestFactory.from_input_source(
            "headless", goal="inspect"),
    )


def test_state_snapshot_is_deferred_then_flushed(tmp_path: Path) -> None:
    state_path = tmp_path / "tasks.json"

    async def scenario() -> None:
        runtime = LocalTaskRuntime(state_path=state_path)
        attach_event_committer(runtime)
        handle = runtime.submit(_make_task(), _IdleExecutor())
        before = state_path.read_text(encoding="utf-8")

        cursor = runtime.record_event(
            handle.task_id, {"phase": "prepare"}, event_type="progress_note")

        assert cursor.sequence >= 1, "游标必须仍然是真实的 journal 序号"
        assert state_path.read_text(encoding="utf-8") == before, (
            "非关键事件的 state 快照不应阻塞事件路径")

        committed = await runtime.flush_journal()
        assert committed >= 1
        after = json.loads(state_path.read_text(encoding="utf-8"))
        assert after != json.loads(before), "flush 之后状态快照必须已更新"
        await runtime.cancel(handle.task_id)

    asyncio.run(scenario())


def test_without_committer_behaviour_is_unchanged(tmp_path: Path) -> None:
    state_path = tmp_path / "tasks.json"

    async def scenario() -> None:
        runtime = LocalTaskRuntime(state_path=state_path)
        handle = runtime.submit(_make_task("turn-2"), _IdleExecutor())
        before = state_path.read_text(encoding="utf-8")
        runtime.record_event(
            handle.task_id, {"phase": "prepare"}, event_type="progress_note")
        assert state_path.read_text(encoding="utf-8") != before, (
            "未挂提交者时必须保持同步写（兼容 SDK / 测试夹具）")
        await runtime.cancel(handle.task_id)

    asyncio.run(scenario())


def test_critical_event_stays_synchronous(tmp_path: Path) -> None:
    state_path = tmp_path / "tasks.json"

    async def scenario() -> None:
        runtime = LocalTaskRuntime(state_path=state_path)
        attach_event_committer(runtime)
        handle = runtime.submit(_make_task("turn-3"), _IdleExecutor())
        before = state_path.read_text(encoding="utf-8")

        runtime.record_checkpoint(
            handle.task_id,
            RuntimeCheckpointRef(
                checkpoint_id="ctx-1",
                kind="context",
                turn_id=handle.turn_id,
                task_id=handle.task_id,
            ),
        )

        assert state_path.read_text(encoding="utf-8") != before, (
            "checkpoint 属于关键事件，必须当场落盘")
        await runtime.cancel(handle.task_id)

    asyncio.run(scenario())


def test_write_failure_surfaces_at_barrier(tmp_path: Path) -> None:
    state_path = tmp_path / "tasks.json"

    async def scenario() -> None:
        runtime = LocalTaskRuntime(state_path=state_path)
        attach_event_committer(runtime)
        handle = runtime.submit(_make_task("turn-4"), _IdleExecutor())
        # 等调度器的 QUEUED→RUNNING 迁移先落盘，再把 _persist 换成坏实现：
        # 否则后台任务会在测试还原之后仍拿着坏函数（异常逃出用例）。
        for _ in range(200):
            if runtime.inspect(handle.task_id).status.value == "running":
                break
            await asyncio.sleep(0.01)

        original = runtime._persist

        def broken(*args: object, **kwargs: object) -> bool:
            raise OSError("disk full")

        runtime._persist = broken
        runtime.record_event(
            handle.task_id, {"phase": "prepare"}, event_type="progress_note")

        with pytest.raises(JournalWriteError, match="disk full"):
            await runtime.flush_journal()

        runtime._persist = original
        await runtime.cancel(handle.task_id)

    asyncio.run(scenario())


def test_query_terminal_barrier_calls_flush() -> None:
    calls: List[str] = []

    class _Handle:
        async def wait(self) -> str:
            calls.append("wait")
            return "done"

    class _Runtime:
        async def flush_journal(self) -> int:
            calls.append("flush")
            return 3

    result = asyncio.run(_wait_and_flush(_Runtime(), _Handle()))

    assert result == "done"
    assert calls == ["wait", "flush"], "终态栅栏必须在结果交给消费者之前执行"


def test_barrier_failure_is_not_swallowed() -> None:
    class _Handle:
        async def wait(self) -> str:
            return "done"

    class _Runtime:
        async def flush_journal(self) -> int:
            raise JournalWriteError("journal unavailable")

    with pytest.raises(JournalWriteError, match="journal unavailable"):
        asyncio.run(_wait_and_flush(_Runtime(), _Handle()))
