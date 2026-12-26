"""外部事件通道的失败可见性（US5）。

守护"发射后不管"不再成立：环境 sink 与 MCP 后台任务的异常必须落成可见事实，
且要有超时，不能让 server 侧请求永久悬挂。
"""

from __future__ import annotations

import asyncio
from typing import List, Tuple

from krelcode.contracts.environment_runtime import EnvironmentLifecycleRecord
from krelcode.execution.mcp.background import BackgroundTaskRunner
from krelcode.scheduling.runtime.environment.events import CompositeEnvironmentEventSink, EnvironmentEventSink


def _record() -> EnvironmentLifecycleRecord:
    return EnvironmentLifecycleRecord(
        environment_id="env-1", action="create", state="ready")


class _OkSink(EnvironmentEventSink):
    def __init__(self) -> None:
        self.seen: List[str] = []

    def record(self, event: EnvironmentLifecycleRecord) -> None:
        self.seen.append(event.environment_id)


class _AsyncOkSink(EnvironmentEventSink):
    def __init__(self) -> None:
        self.seen: List[str] = []

    def record(self, event: EnvironmentLifecycleRecord) -> object:
        async def _later() -> None:
            await asyncio.sleep(0)
            self.seen.append(event.environment_id)

        return _later()


class _BoomSink(EnvironmentEventSink):
    def record(self, event: EnvironmentLifecycleRecord) -> None:
        raise RuntimeError("sink exploded")


def test_sink_failure_is_reported_and_others_still_delivered() -> None:
    failures: List[Tuple[str, BaseException]] = []
    ok = _OkSink()
    async_ok = _AsyncOkSink()
    sink = CompositeEnvironmentEventSink(
        (_BoomSink(), ok, async_ok),
        on_failure=lambda label, exc: failures.append((label, exc)),
    )

    sink.record(_record())

    assert ok.seen == ["env-1"], "其余 sink 必须照常收到事件"
    assert failures, "sink 失败必须可见"
    assert "environment_sink:_BoomSink" == failures[0][0]


def test_async_sink_task_is_observed() -> None:
    failures: List[Tuple[str, BaseException]] = []

    class _AsyncBoomSink(EnvironmentEventSink):
        def record(self, event: EnvironmentLifecycleRecord) -> object:
            async def _boom() -> None:
                await asyncio.sleep(0)
                raise RuntimeError("async sink exploded")

            return _boom()

    async def run() -> None:
        sink = CompositeEnvironmentEventSink(
            (_AsyncBoomSink(),),
            on_failure=lambda label, exc: failures.append((label, exc)),
        )
        sink.record(_record())
        await asyncio.sleep(0.05)
        assert sink.pending_deliveries() == 0

    asyncio.run(run())
    assert failures, "异步 sink 的异常不能被 GC 丢掉"


def test_background_runner_reports_timeout_and_failure() -> None:
    logged: List[str] = []

    async def run() -> BackgroundTaskRunner:
        runner = BackgroundTaskRunner(
            owner="srv", log=logged.append, timeout_seconds=0.01)

        async def slow() -> None:
            await asyncio.sleep(5)

        async def boom() -> None:
            raise ValueError("bad payload")

        runner.spawn(slow(), label="server_request:sampling")
        runner.spawn(boom(), label="notification:progress")
        await runner.quiesce(timeout=1.0)
        return runner

    runner = asyncio.run(run())
    failures = runner.failures
    assert any("超时" in item for item in failures), "超时必须变成可见事实"
    assert any("bad payload" in item for item in failures)
    assert logged, "失败必须写进日志钩子"
    assert runner.pending() == 0, "任务不能泄漏"
