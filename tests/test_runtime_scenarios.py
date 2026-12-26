"""Runtime saturation / cancellation regression scenarios (bounded timing)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.runtime_snapshot import TaskRuntimeSnapshot


def _task(turn_id: str) -> RuntimeTask:
    return RuntimeTask(
        turn_id=turn_id,
        message="inspect",
        application=ApplicationRequestFactory.from_input_source(
            "headless", goal="inspect"),
    )


class _IdleExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        await asyncio.sleep(30)
        return task.message


def test_runtime_saturation_and_bounded_cancellation(tmp_path: Path) -> None:
    """饱和场景：并发槽满时多余任务排队，批量取消在有界时间内收敛。"""

    async def scenario() -> None:
        runtime = LocalTaskRuntime(
            state_path=tmp_path / "tasks.json",
            max_concurrency=2,
        )
        handles = [
            runtime.submit(_task(f"t{i}"), _IdleExecutor())
            for i in range(6)
        ]
        await asyncio.sleep(0.05)
        snapshot = TaskRuntimeSnapshot(runtime).snapshot()
        tasks = snapshot.tasks
        assert tasks is not None
        assert tasks.active == 2, f"max_concurrency=2 应只有 2 个活动任务: {tasks.active}"
        assert tasks.queued == 4, f"其余任务应排队: {tasks.queued}"
        assert tasks.oldest_queue_wait_ms is not None
        capacity = snapshot.capacity
        assert capacity is not None
        assert any(key.startswith("scheduler_") for key in capacity.metrics)

        started = time.monotonic()
        await asyncio.gather(
            *(runtime.cancel(handle.task_id) for handle in handles),
            return_exceptions=True,
        )
        elapsed = time.monotonic() - started
        assert elapsed < 5.0, f"批量取消耗时过长: {elapsed:.2f}s"
        final = TaskRuntimeSnapshot(runtime).snapshot().tasks
        assert final is not None
        assert final.active == 0

    asyncio.run(scenario())
