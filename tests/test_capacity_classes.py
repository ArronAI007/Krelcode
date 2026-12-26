"""按类容量：用户任务与子代理各占自己的槽，合计受总上限（Wave / US1）。

守护两件事：**余量真的可用**（子代理能用到 +2），且**用户任务并发不被放宽**。
"""

from __future__ import annotations

import asyncio
from typing import List

import pytest

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.capacity import (
    CapacityClass,
    capacity_class_for,
)
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.capacity_counts import CapacityCounts, count_states
from krelcode.scheduling.runtime.execution.fair_scheduler import ClassLimits, LocalFairTaskScheduler


def _task(turn_id: str, *, subagent: bool = False) -> RuntimeTask:
    return RuntimeTask(
        turn_id=turn_id,
        message="x",
        application=ApplicationRequestFactory.from_input_source(
            "headless", goal="x"),
        task_id=turn_id,
        metadata={"subagent": True} if subagent else {},
    )


class _Gate:
    """可释放的执行器：先占槽，直到 release。"""

    def __init__(self, release: asyncio.Event) -> None:
        self.release = release
        self.started: List[str] = []

    async def execute(self, task: RuntimeTask) -> str:
        self.started.append(task.task_id)
        await self.release.wait()
        return "ok"


def _limits(user: int, subagent: int, total: int | None) -> ClassLimits:
    return ClassLimits(
        per_class={
            CapacityClass.USER_TASK: user,
            CapacityClass.SUBAGENT: subagent,
        },
        total=total,
    )


def test_capacity_class_uses_identity_not_scheduling_class() -> None:
    assert capacity_class_for({"subagent": True}) is CapacityClass.SUBAGENT
    assert capacity_class_for({}) is CapacityClass.USER_TASK
    assert capacity_class_for(None) is CapacityClass.USER_TASK
    # 顶层独立子代理没有父任务 id，但仍是子代理
    assert capacity_class_for({"subagent": True, "parent_task_id": ""}) is (
        CapacityClass.SUBAGENT)


def test_capacity_counts_are_additive() -> None:
    counts = CapacityCounts(active_user_tasks=2, active_subagents=1, queued=3)
    assert counts.active_total == 3
    assert counts.active_for(CapacityClass.USER_TASK) == 2
    assert counts.active_for(CapacityClass.SUBAGENT) == 1


def test_user_task_slots_stay_at_max_concurrency() -> None:
    """SC-002：子代理不改变用户任务上限。"""

    async def scenario() -> tuple[int, int]:
        runtime = LocalTaskRuntime(
            max_concurrency=2, class_limits=_limits(2, 8, 4))
        release = asyncio.Event()
        executor = _Gate(release)
        tasks = [runtime.submit(_task(f"u{i}"), executor) for i in range(3)]
        await asyncio.sleep(0.05)
        active = sum(
            1 for item in tasks
            if runtime.inspect(item.task_id).status.value == "running")
        started_before_release = len(executor.started)
        release.set()
        for item in tasks:
            await asyncio.gather(item.wait(), return_exceptions=True)
        return active, started_before_release

    active, started = asyncio.run(scenario())
    assert active == 2, f"用户任务活动数必须为 2，实际 {active}"
    assert started == 2


def test_subagents_use_headroom() -> None:
    """SC-001：2 个用户任务 + 2 个子代理 = 4 活动。"""

    async def scenario() -> tuple[int, int]:
        runtime = LocalTaskRuntime(
            max_concurrency=2, class_limits=_limits(2, 8, 4))
        release = asyncio.Event()
        executor = _Gate(release)
        users = [runtime.submit(_task(f"u{i}"), executor) for i in range(2)]
        subs = [
            runtime.submit(_task(f"s{i}", subagent=True), executor)
            for i in range(4)
        ]
        await asyncio.sleep(0.05)
        active = sum(
            1 for item in (*users, *subs)
            if runtime.inspect(item.task_id).status.value == "running")
        started_before_release = len(executor.started)
        release.set()
        for item in (*users, *subs):
            await asyncio.gather(item.wait(), return_exceptions=True)
        return active, started_before_release

    active, started = asyncio.run(scenario())
    assert active == 4, f"总活动数应为 4（用户 2 + 子代理 2），实际 {active}"
    assert started == 4


def test_total_ceiling_holds_for_mixed_classes() -> None:
    async def scenario() -> int:
        runtime = LocalTaskRuntime(
            max_concurrency=2, class_limits=_limits(2, 8, 3))
        release = asyncio.Event()
        executor = _Gate(release)
        items = [
            runtime.submit(_task("u0"), executor),
            runtime.submit(_task("u1"), executor),
            runtime.submit(_task("s0", subagent=True), executor),
            runtime.submit(_task("s1", subagent=True), executor),
        ]
        await asyncio.sleep(0.05)
        active = sum(
            1 for item in items
            if runtime.inspect(item.task_id).status.value == "running")
        release.set()
        for item in items:
            await asyncio.gather(item.wait(), return_exceptions=True)
        return active

    assert asyncio.run(scenario()) == 3, "总上限 3 时不得有第 4 个活动"


def test_released_slot_wakes_queued_subagent() -> None:
    async def scenario() -> str:
        runtime = LocalTaskRuntime(
            max_concurrency=1, class_limits=_limits(1, 1, 1))
        release = asyncio.Event()
        executor = _Gate(release)
        user = runtime.submit(_task("u0"), executor)
        sub = runtime.submit(_task("s0", subagent=True), executor)
        await asyncio.sleep(0.03)
        waiting = runtime.inspect(sub.task_id).status.value
        release.set()
        await asyncio.gather(user.wait(), sub.wait(), return_exceptions=True)
        return waiting

    assert asyncio.run(scenario()) == "queued", "子代理应先排队"
    # 释放后能跑完即证明会按序唤醒


def test_counts_are_single_source() -> None:
    """快照/准入/调度用同一份计数（tokens: count_states）。"""

    async def scenario() -> None:
        runtime = LocalTaskRuntime(
            max_concurrency=2, class_limits=_limits(2, 8, 4))
        release = asyncio.Event()
        executor = _Gate(release)
        runtime.submit(_task("u0"), executor)
        runtime.submit(_task("s0", subagent=True), executor)
        await asyncio.sleep(0.05)
        counts = count_states(runtime.list_tasks(), runtime._task_specs)
        snapshot = runtime._fair_scheduler.class_snapshot()
        assert counts.active_user_tasks == snapshot["user_task"]
        assert counts.active_subagents == snapshot["subagent"]
        release.set()
        for item in runtime.list_tasks():
            if not item.status.terminal:
                await runtime.cancel(item.task_id)

    asyncio.run(scenario())


def test_disabled_total_falls_back_to_class_limits() -> None:
    """total=None 表示"不设总上限"：上限应为各类之和（2+8），不能回落到 max_active。"""

    async def scenario() -> tuple[int, int]:
        runtime = LocalTaskRuntime(
            max_concurrency=2, class_limits=_limits(2, 8, None))
        release = asyncio.Event()
        executor = _Gate(release)
        items = [
            runtime.submit(_task("u0"), executor),
            runtime.submit(_task("u1"), executor),
            *(runtime.submit(_task(f"s{i}", subagent=True), executor)
              for i in range(4)),
        ]
        await asyncio.sleep(0.05)
        active = sum(
            1 for item in items
            if runtime.inspect(item.task_id).status.value == "running")
        started = len(executor.started)
        release.set()
        for item in items:
            await asyncio.gather(item.wait(), return_exceptions=True)
        return active, started

    active, started = asyncio.run(scenario())
    assert active == 6, f"total=None 时应由类上限约束（2+4=6 可运行），实际 {active}"
    assert started == 6


def test_disabled_total_is_surfaced_as_effective_ceiling() -> None:
    """SC-004（T025）：disabled 时快照必须报出实际封顶，而不是只有 None。"""
    from krelcode.scheduling.runtime.execution.runtime_snapshot import TaskRuntimeSnapshot

    async def scenario() -> tuple[int | None, int | None, int | None]:
        runtime = LocalTaskRuntime(
            max_concurrency=2, class_limits=_limits(2, 8, None))
        release = asyncio.Event()
        executor = _Gate(release)
        items = [
            runtime.submit(_task("u0"), executor),
            runtime.submit(_task("u1"), executor),
            *(runtime.submit(_task(f"s{i}", subagent=True), executor)
              for i in range(3)),
        ]
        await asyncio.sleep(0.05)
        view = TaskRuntimeSnapshot(runtime).limit_view()
        scheduler_ceiling = runtime._fair_scheduler.effective_max_active
        payload = view.as_dict()
        release.set()
        for item in items:
            await asyncio.gather(item.wait(), return_exceptions=True)
        return view.total, payload["effective_total"], scheduler_ceiling  # type: ignore[return-value]

    total, effective, scheduler_ceiling = asyncio.run(scenario())
    assert total is None, "disabled 时 total 仍应为 None（显式不设）"
    assert effective == 10, "必须报出按类合计的实际封顶"
    assert effective == scheduler_ceiling, "快照封顶必须等于准入封顶"


def test_capacity_report_uses_settings_subagent_slots() -> None:
    """FR-002（T026）：容量报告与准入同源，不能各自默认 8。"""
    runtime = LocalTaskRuntime(
        max_concurrency=2, class_limits=_limits(2, 3, None))
    assert runtime.capacity.limits.max_subagents == 3


def test_scheduler_rejects_when_class_full() -> None:
    async def scenario() -> bool:
        scheduler = LocalFairTaskScheduler(
            max_active=8, max_active_per_tenant=8,
            class_limits=_limits(0, 0, None))
        task = asyncio.create_task(scheduler.acquire(
            "t1", tenant_id="t", scheduling_class="normal"))
        await asyncio.sleep(0.02)
        blocked = not task.done()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return blocked

    assert asyncio.run(scenario()) is True, "类上限为 0 时不得启动任何任务"


# ---- 启动输出：正常装配不打印，真限流才提示 --------------------------------

class _NoteCollector:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def note(self, message: str) -> None:
        self.messages.append(message)


class _Subagents:
    pass


def test_startup_note_is_silent_for_default_derived_total() -> None:
    """默认配置（total 由 max_concurrency 推导）不得往终端打装配细节。"""
    from krelcode.scheduling.bootstrap.composition.orchestration_limits import wire_orchestration

    context = _NoteCollector()
    subagents = _Subagents()
    wire_orchestration(
        context=context,
        subagents=subagents,
        task_runtime=object(),
        max_concurrency=2,
        max_orchestration_concurrency=None,
    )
    assert context.messages == [], f"启动不该有输出: {context.messages}"


def test_startup_note_warns_only_when_total_constrains_tasks() -> None:
    from krelcode.scheduling.bootstrap.composition.orchestration_limits import wire_orchestration

    context = _NoteCollector()
    wire_orchestration(
        context=context,
        subagents=_Subagents(),
        task_runtime=object(),
        max_concurrency=4,
        max_orchestration_concurrency=1,
    )
    assert len(context.messages) == 1
    message = context.messages[0]
    assert "总上限" in message and "1" in message
    assert "限流" in message, "只有真限流才提示，并说明用户任务也会受影响"
