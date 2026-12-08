"""运行时快照契约与只读聚合器（Wave A，见 quickstart.md §1）。

守护三件事：快照是**只读**的、缺数据时**不伪造 0**、段之间**同源**（不能各算一遍）。
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.runtime_snapshot import (
    REQUIRED_SECTIONS,
    SCHEMA_VERSION,
    RuntimeSnapshot,
    SnapshotSchemaMismatch,
    SnapshotSource,
    ensure_compatible,
)
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.runtime.execution import LocalTaskRuntime
from krelcode.runtime.execution.runtime_snapshot import (
    TaskRuntimeSnapshot,
    persisted_snapshot,
)


class _IdleExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        await asyncio.sleep(30)
        return task.message


def _task(turn_id: str = "t1") -> RuntimeTask:
    return RuntimeTask(
        turn_id=turn_id,
        message="inspect",
        application=ApplicationRequestFactory.from_input_source(
            "headless", goal="inspect"),
    )


def _runtime(tmp_path: Path) -> LocalTaskRuntime:
    return LocalTaskRuntime(state_path=tmp_path / "tasks.json")


def test_snapshot_is_read_only(tmp_path: Path) -> None:
    async def scenario() -> tuple[int, int]:
        runtime = _runtime(tmp_path)
        handle = runtime.submit(_task(), _IdleExecutor())
        await asyncio.sleep(0.01)
        before_seq = runtime.inspect(handle.task_id).sequence
        TaskRuntimeSnapshot(runtime).snapshot()
        after_seq = runtime.inspect(handle.task_id).sequence
        await runtime.cancel(handle.task_id)
        return before_seq, after_seq

    before_seq, after_seq = asyncio.run(scenario())
    assert before_seq == after_seq, "生成快照不得推进状态序列号"


def test_aggregator_only_uses_read_surfaces() -> None:
    """聚合器只允许读；任何写方法（persist/transition/record_event）碰都不许碰。"""

    class _Stub:
        def __init__(self) -> None:
            self.used: set[str] = set()

        def list_tasks(self) -> tuple[()]:
            self.used.add("list_tasks")
            return ()

        @property
        def capacity(self) -> object:
            self.used.add("capacity")
            return type("C", (), {"storage_pressure": 0.0, "limits": type(
                "L", (), {"max_active_tasks": 2})()})()

        def capacity_snapshot(self) -> object:
            self.used.add("capacity_snapshot")
            return type("M", (), {"oldest_queue_wait_ms": None, "drain_state": "serving"})()

        def concurrency_snapshot(self) -> object:
            self.used.add("concurrency_snapshot")
            return type("C", (), {"runtime_active_leases": 0, "fairness": ()})()

        def pending_reconcile_tasks(self) -> tuple[str, ...]:
            self.used.add("pending_reconcile_tasks")
            return ()

        @property
        def _fair_scheduler(self) -> object:
            self.used.add("_fair_scheduler")
            return type("S", (), {
                "priority_aging_interval_seconds": 30.0,
                "background_reserved_slots": 1,
            })()

        def inspect(self, task_id: str) -> object:  # pragma: no cover - 空列表不触发
            self.used.add("inspect")
            raise KeyError(task_id)

        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"聚合器不得访问 {name}（只读快照）")

    stub = _Stub()
    snapshot = TaskRuntimeSnapshot(stub).snapshot()

    assert snapshot.tasks is not None
    assert stub.used <= {
        "list_tasks", "capacity", "capacity_snapshot", "concurrency_snapshot",
        "pending_reconcile_tasks", "_fair_scheduler", "inspect",
    }, f"聚合器只能读这些面: {sorted(stub.used)}"


def test_snapshot_sections_complete(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    snapshot = TaskRuntimeSnapshot(runtime).snapshot()
    keys = set(snapshot.as_dict())
    missing = [name for name in REQUIRED_SECTIONS if name not in keys]
    assert not missing, f"快照缺必需段: {missing}"
    assert snapshot.source is SnapshotSource.LIVE
    assert snapshot.schema_version == SCHEMA_VERSION


def test_unavailable_source_does_not_fake_zero(tmp_path: Path) -> None:
    snapshot = persisted_snapshot(tmp_path / "missing-state-dir")
    payload = snapshot.as_dict()
    assert snapshot.source is SnapshotSource.PERSISTED
    for section in ("leases", "fairness", "delivery", "stream", "subagents", "capacity"):
        assert payload[section] is None, f"{section} 在非 live 视图里必须是 null，不能是 0"
    assert payload["unavailable_reason"], "必须说明为什么拿不到"


def test_available_source_never_fakes_zero() -> None:
    snapshot = RuntimeSnapshot(
        source=SnapshotSource.UNAVAILABLE, unavailable_reason="runtime 未运行")
    payload = snapshot.as_dict()
    assert payload["tasks"] is None
    for section in ("leases", "fairness", "delivery", "stream"):
        assert payload[section] is None


def test_active_and_queued_match_by_status(tmp_path: Path) -> None:
    async def scenario() -> tuple[int, int, dict[str, int]]:
        runtime = _runtime(tmp_path)
        first = runtime.submit(_task("a"), _IdleExecutor())
        second = runtime.submit(_task("b"), _IdleExecutor())
        await asyncio.sleep(0.01)
        section = TaskRuntimeSnapshot(runtime).snapshot().tasks
        assert section is not None
        await runtime.cancel(first.task_id)
        await runtime.cancel(second.task_id)
        return section.active, section.queued, dict(section.by_status)

    active, queued, by_status = asyncio.run(scenario())
    assert active + queued == sum(
        by_status.get(key, 0) for key in ("running", "retrying", "queued"))


def test_subagents_not_folded_into_tasks(tmp_path: Path) -> None:
    async def scenario() -> tuple[int, int, int | None]:
        runtime = _runtime(tmp_path)
        handle = runtime.submit(_task(), _IdleExecutor())
        await asyncio.sleep(0.01)
        idle = TaskRuntimeSnapshot(runtime).snapshot()
        busy = TaskRuntimeSnapshot(
            runtime, subagent_utilization_provider=lambda: (3, 8)).snapshot()
        baseline_active = idle.tasks.active if idle.tasks else 0
        subagents = busy.subagents
        assert subagents is not None
        await runtime.cancel(handle.task_id)
        return baseline_active, subagents.active, subagents.slots_total

    baseline_active, subagent_active, slots = asyncio.run(scenario())
    assert subagent_active == 3
    assert slots == 8
    assert baseline_active <= 1, "子代理不得计入任务活动数"


def test_reconcile_and_delivery_project_same_source(tmp_path: Path) -> None:
    async def scenario() -> tuple[tuple[str, ...], tuple[str, ...]]:
        runtime = _runtime(tmp_path)
        snapshot = TaskRuntimeSnapshot(
            runtime,
            delivery_health_provider=lambda: (("recorder", 2, "timeout", 5),),
        ).snapshot()
        delivery = snapshot.delivery
        assert delivery is not None and delivery.total_failures == 2
        reconcile = snapshot.reconcile
        assert reconcile is not None
        return reconcile.pending and tuple(
            item.task_id for item in reconcile.pending
        ) or (), tuple(runtime.pending_reconcile_tasks())

    from_snapshot, from_runtime = asyncio.run(scenario())
    assert from_snapshot == from_runtime, "待对账必须同源，不能另算一遍"


def test_schema_mismatch_is_reported() -> None:
    ensure_compatible(SCHEMA_VERSION)
    with pytest.raises(SnapshotSchemaMismatch, match="版本不匹配"):
        ensure_compatible(SCHEMA_VERSION + 1)


def test_snapshot_cost_is_bounded(tmp_path: Path) -> None:
    async def scenario() -> float:
        runtime = _runtime(tmp_path)
        handle = runtime.submit(_task(), _IdleExecutor())
        await asyncio.sleep(0.01)
        snapshotter = TaskRuntimeSnapshot(runtime)
        started = time.monotonic()
        for _ in range(1000):
            snapshotter.snapshot()
        elapsed = time.monotonic() - started
        await runtime.cancel(handle.task_id)
        return elapsed

    elapsed = asyncio.run(scenario())
    assert elapsed < 2.0, f"1000 次快照耗时过长: {elapsed:.2f}s"


def test_persisted_snapshot_reports_pending_reconcile(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    marker = state_dir / "task-1"
    marker.mkdir(parents=True)
    (marker / "state.json").write_text(json.dumps({
        "task_id": "task-1",
        "status": "cancelling",
        "updated_at": 1000.0,
        "error_info": {
            "details": {"pending_reconcile": True, "residual_state": "task_reap"},
        },
    }), encoding="utf-8")

    snapshot = persisted_snapshot(state_dir, clock=lambda: 1005.0)
    reconcile = snapshot.reconcile
    assert reconcile is not None
    assert reconcile.pending_count == 1
    row = reconcile.pending[0]
    assert row.task_id == "task-1"
    assert row.residual_state == "task_reap"
    assert row.since_ms == 5000
