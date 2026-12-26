"""待对账取消的收口与三者一致性（T026）。

守护的是"收尾超预算不能变成永远停在 CANCELLING，也不能被假装成已取消"：
只有物理任务确实结束时才收口，仍在跑的必须继续待对账。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.runtime_state import RuntimeTaskStatus
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.task_cancel_budget import mark_pending_cancel


class _IdleExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        await asyncio.sleep(30)
        return task.message


def _task(turn_id: str) -> RuntimeTask:
    return RuntimeTask(
        turn_id=turn_id,
        message="inspect",
        application=ApplicationRequestFactory.from_input_source(
            "headless", goal="inspect"),
    )


def test_pending_reconcile_is_listed_and_closed(tmp_path: Path) -> None:
    state_path = tmp_path / "tasks.json"

    async def scenario() -> None:
        runtime = LocalTaskRuntime(state_path=state_path)
        handle = runtime.submit(_task("turn-a"), _IdleExecutor())
        # 模拟"收尾超预算"：停在 CANCELLING 并写 pending_reconcile。
        runtime._states[handle.task_id] = mark_pending_cancel(
            runtime.inspect(handle.task_id))
        assert runtime.pending_reconcile_tasks() == (handle.task_id,)

        physical = runtime._tasks.get(handle.task_id)
        assert physical is not None
        await asyncio.gather(physical, return_exceptions=True)

        closed = runtime.reconcile_pending_cancels()
        assert closed == (handle.task_id,)
        state = runtime.inspect(handle.task_id)
        assert state.status is RuntimeTaskStatus.CANCELLED
        assert state.error_info is None
        assert state.lease is None

    asyncio.run(scenario())


def test_running_task_is_not_closed_prematurely(tmp_path: Path) -> None:
    state_path = tmp_path / "tasks.json"

    async def scenario() -> None:
        runtime = LocalTaskRuntime(state_path=state_path)
        handle = runtime.submit(_task("turn-b"), _IdleExecutor())
        runtime._states[handle.task_id] = mark_pending_cancel(
            runtime.inspect(handle.task_id))

        # 物理任务仍在跑（sleep 30）：不允许收口。
        assert runtime.reconcile_pending_cancels() == ()
        assert runtime.inspect(handle.task_id).status is RuntimeTaskStatus.CANCELLING
        assert runtime.pending_reconcile_tasks() == (handle.task_id,)

        await runtime.cancel(handle.task_id)
        assert runtime.inspect(handle.task_id).status is RuntimeTaskStatus.CANCELLED

    asyncio.run(scenario())


def test_reconcile_is_idempotent_and_persisted(tmp_path: Path) -> None:
    state_path = tmp_path / "tasks.json"

    async def scenario() -> None:
        runtime = LocalTaskRuntime(state_path=state_path)
        handle = runtime.submit(_task("turn-c"), _IdleExecutor())
        runtime._states[handle.task_id] = mark_pending_cancel(
            runtime.inspect(handle.task_id))
        physical = runtime._tasks.get(handle.task_id)
        assert physical is not None
        await asyncio.gather(physical, return_exceptions=True)

        assert runtime.reconcile_pending_cancels() == (handle.task_id,)
        assert runtime.reconcile_pending_cancels() == ()

        reopened = LocalTaskRuntime(state_path=state_path)
        assert reopened.inspect(handle.task_id).status is RuntimeTaskStatus.CANCELLED

    asyncio.run(scenario())


def test_terminal_states_are_untouched(tmp_path: Path) -> None:
    state_path = tmp_path / "tasks.json"

    async def scenario() -> None:
        runtime = LocalTaskRuntime(state_path=state_path)
        handle = runtime.submit(_task("turn-d"), _IdleExecutor())
        await runtime.cancel(handle.task_id)
        before = runtime.inspect(handle.task_id)
        assert runtime.pending_reconcile_tasks() == ()
        assert runtime.reconcile_pending_cancels() == ()
        after = runtime.inspect(handle.task_id)
        assert after.status is before.status
        assert after.sequence == before.sequence

    asyncio.run(scenario())
