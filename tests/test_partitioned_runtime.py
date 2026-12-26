"""Partitioned state, commit queue, pressure, metrics and tiering tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.checkpoint import CheckpointMetrics
from krelcode.contracts.capacity import CapacityReasonCode
from krelcode.contracts.durable_execution import StateTierPolicy
from krelcode.contracts.runtime_task import DurabilityProfile, RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.task_lifecycle import TaskEventCursor
from krelcode.scheduling.runtime.capacity import CapacityLimits, LocalCapacityController
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.state_tiering import LocalStateTierManager
from krelcode.scheduling.runtime.execution.task_commit_queue import LocalTaskCommitQueue, TaskCommitOperation
from krelcode.scheduling.runtime.execution.fair_scheduler import LocalFairTaskScheduler
from krelcode.state.storage.checkpoint_metrics_store import LocalCheckpointMetricsStore
from krelcode.state.storage.recovery_bundle_store import LocalTaskRecoveryBundleStore
from krelcode.state.storage.state_pointer_store import LocalPartitionedStatePointerStore
from krelcode.contracts.runtime_state import TaskRecoveryBundle


def _task(task_id: str, tenant_id: str = "tenant-1") -> RuntimeTask:
    return RuntimeTask(
        task_id=task_id,
        turn_id=f"turn-{task_id}",
        message="partition task",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="partition task",
        ),
        identity=replace_identity(tenant_id),
    )


def replace_identity(tenant_id: str):
    from dataclasses import replace
    from krelcode.contracts.identity import RuntimeIdentity

    return replace(RuntimeIdentity(), tenant_id=tenant_id)


class _ImmediateExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        await asyncio.sleep(0)
        return f"done:{task.task_id}"


class _BlockingExecutor(RuntimeTaskExecutorPort):
    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def execute(self, task: RuntimeTask) -> str:
        self.started.set()
        await asyncio.sleep(30)
        return "never"


def test_runtime_uses_partitioned_state_and_pointer_layout(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        state_directory = tmp_path / "runtime" / "tasks"
        pointers = LocalPartitionedStatePointerStore(state_directory)

        def runtime() -> LocalTaskRuntime:
            return LocalTaskRuntime(
                state_path=tmp_path / "runtime" / "tasks.json",
                state_directory=state_directory,
                state_pointer_store=pointers,
            )

        first = runtime()
        one = first.submit(_task("partition-1"), _ImmediateExecutor())
        two = first.submit(_task("partition-2"), _ImmediateExecutor())
        await one.wait()
        await two.wait()
        await first.close()
        assert len(list(state_directory.glob("*/state.json"))) == 2
        assert len(list(state_directory.glob("*/pointer.json"))) == 2

        restarted = runtime()
        assert restarted.inspect("partition-1").status.value == "completed"
        assert restarted.inspect("partition-2").status.value == "completed"

    asyncio.run(scenario())


def test_ephemeral_profile_flushes_on_checkpoint(tmp_path: Path) -> None:
    async def scenario() -> None:
        directory = tmp_path / "tasks"
        runtime = LocalTaskRuntime(
            state_directory=directory,
            state_pointer_store=LocalPartitionedStatePointerStore(directory),
            durability_profile=DurabilityProfile.EPHEMERAL,
        )
        executor = _BlockingExecutor()
        handle = runtime.submit(_task("ephemeral"), executor)
        await executor.started.wait()
        assert not list(directory.glob("*/state.json"))

        checkpoint = runtime.request_checkpoint(
            handle.task_id,
            "manual",
            reason="force durable checkpoint",
        )
        assert checkpoint is not None
        assert len(list(directory.glob("*/state.json"))) == 1
        await runtime.cancel(handle.task_id)

    asyncio.run(scenario())


def test_commit_queue_preserves_per_task_order_and_coalesces() -> None:
    queue = LocalTaskCommitQueue(max_pending=4, max_workers=2)
    order: list[int] = []

    def operation(sequence: int):
        def run() -> str:
            order.append(sequence)
            return ""
        return run

    result = queue.submit(
        (
            TaskCommitOperation("task-1", 0, operation(1)),
            TaskCommitOperation("task-1", 0, operation(2)),
            TaskCommitOperation("task-2", 0, operation(3)),
        ),
        profile=DurabilityProfile.BALANCED,
    )
    assert result.errors == ()
    assert order.count(2) == 1
    assert order.count(1) == 0
    assert queue.stats()["coalesced"] >= 1


def test_storage_pressure_blocks_capacity_admission() -> None:
    controller = LocalCapacityController(CapacityLimits(
        max_active_tasks=2,
        max_queued_tasks=2,
        max_active_per_tenant=2,
        max_queued_per_tenant=2,
    ))
    controller.update_storage_pressure(0.96)
    decision = controller.admit(
        task_id="task-1",
        tenant_id="tenant-1",
        active=0,
        queued=0,
        ready=0,
    )
    assert not decision.allowed
    assert decision.reason_code is CapacityReasonCode.STORAGE_PRESSURE


def test_tenant_quota_prevents_single_tenant_burst() -> None:
    controller = LocalCapacityController(CapacityLimits(
        max_active_tasks=4,
        max_queued_tasks=4,
        max_active_per_tenant=1,
        max_queued_per_tenant=0,
    ))
    first = controller.admit(
        task_id="task-1",
        tenant_id="tenant-1",
        active=0,
        queued=0,
        ready=0,
    )
    second = controller.admit(
        task_id="task-2",
        tenant_id="tenant-1",
        active=0,
        queued=1,
        ready=0,
    )
    assert first.allowed
    assert not second.allowed
    assert second.reason_code is CapacityReasonCode.TENANT_QUOTA_EXHAUSTED


def test_fair_scheduler_runs_other_tenant_after_release() -> None:
    async def scenario() -> None:
        scheduler = LocalFairTaskScheduler(
            max_active=1,
            max_active_per_tenant=1,
            background_reserved_slots=0,
        )
        await scheduler.acquire(
            "task-a",
            tenant_id="tenant-a",
            scheduling_class="interactive",
        )
        waiting = asyncio.create_task(scheduler.acquire(
            "task-b",
            tenant_id="tenant-b",
            scheduling_class="background",
        ))
        await asyncio.sleep(0)
        assert not waiting.done()
        await scheduler.release(
            "task-a",
            tenant_id="tenant-a",
            scheduling_class="interactive",
        )
        await waiting
        await scheduler.release(
            "task-b",
            tenant_id="tenant-b",
            scheduling_class="background",
        )

    asyncio.run(scenario())


def test_recovery_bundle_latest_index_is_updated_on_delete(
    tmp_path: Path,
) -> None:
    store = LocalTaskRecoveryBundleStore(tmp_path / "bundles")
    first = store.record(TaskRecoveryBundle(
        bundle_id="bundle-1",
        task_id="task-1",
        checkpoint_id="checkpoint-1",
        state_sequence=1,
        event_cursor=TaskEventCursor(),
        task_status="interrupted",
    ))
    second = store.record(TaskRecoveryBundle(
        bundle_id="bundle-2",
        task_id="task-1",
        checkpoint_id="checkpoint-2",
        state_sequence=2,
        event_cursor=TaskEventCursor(),
        task_status="interrupted",
    ))
    assert store.latest_for_task("task-1").bundle_id == second.bundle_id
    assert list((tmp_path / "bundles" / "_index").glob("*.json"))
    assert store.delete(second.bundle_id)
    assert store.latest_for_task("task-1").bundle_id == first.bundle_id


def test_metrics_store_uses_append_only_jsonl(tmp_path: Path) -> None:
    path = tmp_path / "metrics.jsonl"
    store = LocalCheckpointMetricsStore(path)
    for index in range(2):
        store.record(CheckpointMetrics(
            task_id="task-1",
            checkpoint_id=f"checkpoint-{index}",
            bundle_id=f"bundle-{index}",
            trigger="manual",
            size_bytes=100,
        ))
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert all(json.loads(line)["task_id"] == "task-1" for line in lines)


def test_state_tier_manager_archives_completed_task(tmp_path: Path) -> None:
    async def scenario() -> None:
        directory = tmp_path / "tasks"
        manager = LocalStateTierManager(
            tmp_path / "tiers",
            policy=StateTierPolicy(
                warm_after_seconds=0,
                cold_after_seconds=10_000,
            ),
        )
        runtime = LocalTaskRuntime(
            state_directory=directory,
            state_pointer_store=LocalPartitionedStatePointerStore(directory),
            state_tier_manager=manager,
        )
        handle = runtime.submit(_task("archive-task"), _ImmediateExecutor())
        await handle.wait()
        result = runtime.archive_task_state(handle.task_id)
        assert result is not None
        assert result.temperature.value == "warm"
        archived = runtime.load_archived_task_state(handle.task_id)
        assert archived is not None
        assert archived["task_id"] == handle.task_id

    asyncio.run(scenario())
