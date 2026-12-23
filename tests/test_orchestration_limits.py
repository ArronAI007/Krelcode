"""编排并发上限：任务与子代理共享一个全局天花板。

以前是两个互不相干的旋钮：`runtime.max_concurrency=2`（任务槽）与 `max_subagents=8`
（子代理信号量），子代理不占任务槽 → 极端情况 2×8=16 路并发，没有任何总量约束。
`OrchestrationLimiter` 补上这个总量上限：total<=0 表示不限制（历史行为不变），
配置后子代理会让路给正在运行的任务。
"""

from __future__ import annotations

import asyncio

from krelcode.runtime.orchestration.limiter import (
    OrchestrationLimiter,
    OrchestrationLimiterPort,
)


def test_zero_total_means_no_limit() -> None:
    limiter = OrchestrationLimiter(total=0, task_active=lambda: 99)

    async def run() -> None:
        for _ in range(20):
            await limiter.acquire_subagent()

    asyncio.run(run())
    assert limiter.active_subagents == 20
    assert limiter.snapshot().saturated is False


def test_tasks_occupy_the_shared_ceiling() -> None:
    tasks = {"active": 2}
    limiter = OrchestrationLimiter(
        total=3, task_active=lambda: tasks["active"], poll_interval=0.005)

    async def run() -> None:
        # 2 个任务已占用 → 只剩 1 个子代理名额
        await limiter.acquire_subagent()
        assert limiter.active_subagents == 1
        # 再要一个会等待：先确认它确实在等
        pending = asyncio.ensure_future(limiter.acquire_subagent())
        await asyncio.sleep(0.05)
        assert not pending.done()
        # 任务释放后名额出现
        tasks["active"] = 0
        await asyncio.wait_for(pending, timeout=1.0)
        assert limiter.active_subagents == 2

    asyncio.run(run())


def test_release_is_idempotent() -> None:
    limiter = OrchestrationLimiter(total=2, task_active=lambda: 0)
    asyncio.run(limiter.acquire_subagent())
    limiter.release_subagent()
    limiter.release_subagent()          # 多还一次不应变成负数
    assert limiter.active_subagents == 0


def test_snapshot_reports_both_sides() -> None:
    limiter = OrchestrationLimiter(total=5, task_active=lambda: 2)
    asyncio.run(limiter.acquire_subagent())

    snapshot = limiter.snapshot()

    assert snapshot.as_dict() == {
        "total": 5,
        "active_tasks": 2,
        "active_subagents": 1,
        "active": 3,
        "saturated": False,
        "waiting": 0,
        "observation_error": "",
        "source": "",
        "basis": "",
    }


def test_observation_failure_never_blocks() -> None:
    def broken() -> int:
        raise RuntimeError("runtime gone")

    limiter = OrchestrationLimiter(total=1, task_active=broken)

    asyncio.run(asyncio.wait_for(limiter.acquire_subagent(), timeout=1.0))
    assert limiter.active_subagents == 1


def test_limiter_satisfies_the_port() -> None:
    limiter: OrchestrationLimiterPort = OrchestrationLimiter(total=1)
    assert hasattr(limiter, "acquire_subagent")
    assert hasattr(limiter, "release_subagent")


def test_release_wakes_waiter_without_waiting_for_poll() -> None:
    """事件唤醒：release 立即叫醒等待者，不必等轮询兜底间隔。"""
    limiter = OrchestrationLimiter(
        total=1, task_active=lambda: 0, poll_interval=5.0)

    async def run() -> None:
        await limiter.acquire_subagent()
        pending = asyncio.ensure_future(limiter.acquire_subagent())
        await asyncio.sleep(0.02)
        assert not pending.done()
        assert limiter.snapshot().waiting == 1
        limiter.release_subagent()
        await asyncio.wait_for(pending, timeout=0.5)
        assert limiter.active_subagents == 1
        assert limiter.snapshot().waiting == 0

    asyncio.run(run())


def test_observation_failure_is_reported_not_swallowed() -> None:
    def broken() -> int:
        raise RuntimeError("runtime gone")

    limiter = OrchestrationLimiter(total=2, task_active=broken)
    snapshot = limiter.snapshot()
    assert snapshot.active_tasks == 0
    assert "RuntimeError: runtime gone" in snapshot.observation_error
    assert "runtime gone" in str(snapshot.as_dict()["observation_error"])


def test_snapshot_carries_source_and_basis() -> None:
    limiter = OrchestrationLimiter(
        total=4, task_active=lambda: 0, source="derived",
        basis="max_concurrency+2=4")
    data = limiter.snapshot().as_dict()
    assert data["source"] == "derived"
    assert data["basis"] == "max_concurrency+2=4"
