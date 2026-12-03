"""Async submission, scheduling, rebuild, notification and backpressure tests."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.capacity import (
    BackpressureMode,
    CapacityReasonCode,
    TaskSchedulingClass,
)
from krelcode.contracts.checkpoint import CheckpointTrigger
from krelcode.contracts.runtime_task import (
    AcceptanceContractReference,
    RuntimeTask,
    TaskPriority,
    TaskSelectionConstraints,
    TaskSubmission,
    acceptance_contract_digest,
)
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.task_lifecycle import TaskEventCursor
from krelcode.contracts.side_effects import SideEffectStatus, TaskSideEffectRecord
from krelcode.contracts.task_notifications import (
    TaskNotificationPage,
    TaskReconciliationAction,
    TaskStateNotification,
)
from krelcode.runtime.capacity import CapacityLimits, LocalCapacityController
from krelcode.runtime.execution import (
    LocalFairTaskScheduler,
    LocalTaskNotificationHub,
    LocalTaskRuntime,
    TaskSchedulingReconciler,
    TaskSchedulingRebuildPolicy,
)
from krelcode.runtime.execution.task_state_store import (
    task_from_mapping,
    task_to_mapping,
)


def _task(task_id: str) -> RuntimeTask:
    return RuntimeTask(
        task_id=task_id,
        turn_id=f"turn-{task_id}",
        message="async task",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="async task",
        ),
    )


class _ImmediateExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        return f"done:{task.task_id}"


def test_task_submission_uses_existing_acceptance_contract() -> None:
    task = _task("submission-task")
    digest = acceptance_contract_digest(task.application.acceptance)
    submission = TaskSubmission(
        name="Nightly dependency audit",
        task=task,
        acceptance_ref=AcceptanceContractReference(
            contract_id="acceptance:nightly-audit",
            version="1",
            digest=digest,
        ),
        not_before=time.time() + 60,
        priority=TaskPriority.HIGH,
        selection=TaskSelectionConstraints(
            agent_definition="audit-agent",
            capability_tags=("repository", "security"),
            version_range=">=1.0.0",
            environment_requirements=("network",),
            workspace_id="workspace-1",
        ),
        session_id="session-1",
    )
    normalized = submission.to_runtime_task()
    assert normalized.display_name == "Nightly dependency audit"
    assert normalized.priority is TaskPriority.HIGH
    assert normalized.origin_session_id == "session-1"
    assert normalized.acceptance_ref == submission.acceptance_ref
    assert normalized.application.acceptance is task.application.acceptance
    restored = task_from_mapping(task_to_mapping(normalized))
    assert restored.display_name == normalized.display_name
    assert restored.priority is TaskPriority.HIGH
    assert restored.selection == normalized.selection
    assert restored.acceptance_ref == normalized.acceptance_ref
    with pytest.raises(ValueError):
        TaskSubmission(
            name="invalid",
            task=task,
            acceptance_ref=AcceptanceContractReference(
                contract_id="acceptance:invalid",
                digest="0" * 64,
            ),
        )


def test_queue_orders_priority_then_fifo_with_tenant_isolation() -> None:
    async def scenario() -> None:
        scheduler = LocalFairTaskScheduler(
            max_active=1,
            max_active_per_tenant=1,
            background_reserved_slots=0,
        )
        order: list[str] = []
        gate = asyncio.Event()

        async def run(
            name: str,
            priority: TaskPriority,
            hold_gate: asyncio.Event | None = None,
        ) -> None:
            await scheduler.acquire(
                name,
                tenant_id="tenant-a",
                scheduling_class=TaskSchedulingClass.NORMAL,
                priority=priority,
            )
            order.append(name)
            if hold_gate is not None:
                await hold_gate.wait()
            await scheduler.release(
                name,
                tenant_id="tenant-a",
                scheduling_class=TaskSchedulingClass.NORMAL,
                priority=priority,
            )

        holder = asyncio.create_task(run(
            "holder", TaskPriority.NORMAL, gate))
        await asyncio.sleep(0)
        low = asyncio.create_task(run("low", TaskPriority.LOW))
        normal_a = asyncio.create_task(run("normal-a", TaskPriority.NORMAL))
        normal_b = asyncio.create_task(run("normal-b", TaskPriority.NORMAL))
        high = asyncio.create_task(run("high", TaskPriority.HIGH))
        await asyncio.sleep(0.01)
        gate.set()
        await asyncio.gather(
            holder, low, normal_a, normal_b, high)
        assert order == ["holder", "high", "normal-a", "normal-b", "low"]

        scheduler = LocalFairTaskScheduler(
            max_active=2,
            max_active_per_tenant=1,
            background_reserved_slots=0,
        )
        tenant_gate = asyncio.Event()

        async def tenant_task(name: str, tenant: str) -> None:
            await scheduler.acquire(
                name,
                tenant_id=tenant,
                scheduling_class=TaskSchedulingClass.NORMAL,
            )
            await tenant_gate.wait()
            await scheduler.release(
                name,
                tenant_id=tenant,
                scheduling_class=TaskSchedulingClass.NORMAL,
            )

        a1 = asyncio.create_task(tenant_task("a1", "tenant-a"))
        a2 = asyncio.create_task(tenant_task("a2", "tenant-a"))
        b1 = asyncio.create_task(tenant_task("b1", "tenant-b"))
        await asyncio.sleep(0)
        assert scheduler.snapshot()["active"] == 2.0
        assert not a2.done()
        tenant_gate.set()
        await asyncio.gather(a1, a2, b1)

    asyncio.run(scenario())


def test_low_priority_ages_to_avoid_starvation() -> None:
    async def scenario() -> None:
        scheduler = LocalFairTaskScheduler(
            max_active=1,
            max_active_per_tenant=1,
            background_reserved_slots=0,
            priority_aging_interval_seconds=0.001,
            max_priority_boost=3,
        )
        order: list[str] = []

        async def run(name: str, priority: TaskPriority) -> None:
            await scheduler.acquire(
                name,
                tenant_id="tenant-a",
                scheduling_class=TaskSchedulingClass.NORMAL,
                priority=priority,
            )
            order.append(name)
            await scheduler.release(
                name,
                tenant_id="tenant-a",
                scheduling_class=TaskSchedulingClass.NORMAL,
            )

        holder = asyncio.create_task(run("holder", TaskPriority.NORMAL))
        await asyncio.sleep(0)
        low = asyncio.create_task(run("aged-low", TaskPriority.LOW))
        await asyncio.sleep(0.01)
        high = asyncio.create_task(run("fresh-high", TaskPriority.HIGH))
        await asyncio.sleep(0)
        await asyncio.gather(holder, low, high)
        assert order == ["holder", "aged-low", "fresh-high"]

    asyncio.run(scenario())


def test_runtime_respects_not_before_before_dispatch() -> None:
    class RecordingExecutor(RuntimeTaskExecutorPort):
        def __init__(self) -> None:
            self.started_at = 0.0

        async def execute(self, task: RuntimeTask) -> str:
            self.started_at = time.time()
            return "scheduled"

    async def scenario() -> None:
        runtime = LocalTaskRuntime()
        executor = RecordingExecutor()
        not_before = time.time() + 0.03
        task = _task("delayed-task")
        task = TaskSubmission(
            name="Delayed task",
            task=task,
            acceptance_ref=AcceptanceContractReference(
                contract_id="acceptance:delayed",
                digest=acceptance_contract_digest(
                    task.application.acceptance),
            ),
            not_before=not_before,
            priority=TaskPriority.NORMAL,
        ).to_runtime_task()
        handle = runtime.submit(task, executor)
        await asyncio.sleep(0.005)
        assert executor.started_at == 0.0
        assert await handle.wait() == "scheduled"
        assert executor.started_at >= not_before

    asyncio.run(scenario())


def test_scheduler_rebuild_requires_checkpoint_and_reconciles_unknown(
    tmp_path: Path,
) -> None:
    class BlockingExecutor(RuntimeTaskExecutorPort):
        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def execute(self, task: RuntimeTask) -> str:
            self.started.set()
            await asyncio.sleep(30)
            return "never"

    async def scenario() -> None:
        state_path = tmp_path / "tasks.json"
        runtime = LocalTaskRuntime(state_path=state_path)
        blocking = BlockingExecutor()
        handle = runtime.submit(
            replace(_task("rebuild-safe"), resume_on_restart=True),
            blocking,
        )
        await blocking.started.wait()
        checkpoint = runtime.request_checkpoint(
            handle.task_id,
            CheckpointTrigger.MANUAL,
            reason="rebuild test",
        )
        assert checkpoint is not None
        await runtime.preserve_for_restart()
        await runtime.close()

        restored = LocalTaskRuntime(state_path=state_path)
        results = await restored.rebuild_schedulable_tasks({
            handle.task_id: _ImmediateExecutor(),
        })
        assert results[0].action.value == "scheduled"
        assert await restored.wait(handle.task_id) == f"done:{handle.task_id}"

        blocked_runtime = LocalTaskRuntime(
            state_path=state_path.with_name(state_path.name + ".blocked"))
        blocked_executor = BlockingExecutor()
        blocked_handle = blocked_runtime.submit(
            replace(_task("rebuild-unknown"), resume_on_restart=True),
            blocked_executor,
        )
        await blocked_executor.started.wait()
        blocked_runtime.record_side_effect(
            blocked_handle.task_id,
            TaskSideEffectRecord(
                effect_id="unknown-effect",
                task_id=blocked_handle.task_id,
                kind="external_state",
                resource="release",
                status=SideEffectStatus.UNKNOWN,
                external_object_id="release-1",
                external_system="release-service",
            ),
        )
        checkpoint = blocked_runtime.request_checkpoint(
            blocked_handle.task_id,
            CheckpointTrigger.MANUAL,
            reason="unknown side effect",
        )
        assert checkpoint is not None
        await blocked_runtime.preserve_for_restart()
        await blocked_runtime.close()
        restored_blocked = LocalTaskRuntime(
            state_path=blocked_runtime.state_path)
        blocked = await restored_blocked.rebuild_schedulable_tasks(
            {blocked_handle.task_id: _ImmediateExecutor()},
            policy=TaskSchedulingRebuildPolicy(),
        )
        assert blocked[0].action.value == "blocked"
        assert any(
            check.code == "scheduler.side_effects"
            and not check.passed
            for check in blocked[0].checks
        )

    asyncio.run(scenario())


def test_cursor_notifications_are_hints_and_reconciler_reads_state() -> None:
    async def scenario() -> None:
        hub = LocalTaskNotificationHub(max_notifications_per_task=64)
        runtime = LocalTaskRuntime(notification_sink=hub)
        handle = runtime.submit(_task("notified-task"), _ImmediateExecutor())
        assert await handle.wait() == "done:notified-task"
        page = hub.poll(handle.task_id)
        assert page.notifications
        assert page.authoritative_read_required
        assert page.latest_sequence == runtime.inspect(
            handle.task_id).event_cursor.sequence

        class LostSource:
            def poll(
                self,
                task_id: str,
                *,
                after_sequence: int = 0,
                limit: int = 256,
            ) -> TaskNotificationPage:
                return TaskNotificationPage(
                    task_id=task_id,
                    after_sequence=after_sequence,
                    latest_sequence=after_sequence + 2,
                    lost_events=True,
                )

        class FailingExecutorProbe:
            async def observe_task(self, task_id: str) -> object:
                raise OSError("worker unavailable")

        reconciler = TaskSchedulingReconciler(
            runtime,
            notification_source=LostSource(),
            executor_observation=FailingExecutorProbe(),
        )
        result = await reconciler.reconcile(
            handle.task_id, after_sequence=1)
        assert result.state.status.value == "completed"
        assert result.action in {
            TaskReconciliationAction.REFRESH_AUTHORITATIVE_STATE,
            TaskReconciliationAction.EXECUTOR_STATUS_UNKNOWN,
        }

        lost_hub = LocalTaskNotificationHub(max_notifications_per_task=1)
        for sequence in (1, 2, 3):
            lost_hub.publish(TaskStateNotification(
                task_id="lost-task",
                state_sequence=sequence,
                cursor=TaskEventCursor(
                    sequence=sequence,
                    updated_at=float(sequence),
                ),
                status="running",
            ))
        lost = lost_hub.poll("lost-task", after_sequence=1)
        assert lost.lost_events
        assert lost.latest_sequence == 3

    asyncio.run(scenario())


def test_adaptive_backpressure_sheds_low_priority_before_full() -> None:
    controller = LocalCapacityController(CapacityLimits(
        max_active_tasks=2,
        max_queued_tasks=10,
        max_active_per_tenant=2,
        max_queued_per_tenant=10,
        shed_low_priority_queue_ratio=0.9,
        backpressure_wait_p99_ms=100,
        minimum_completion_rate_per_second=0.1,
    ))
    controller.task_terminal("previous-task", "tenant-1")
    state = controller.backpressure_snapshot(
        task_queued=9,
        queue_wait_p95_ms=80,
        queue_wait_p99_ms=200,
    )
    assert state.mode is BackpressureMode.SHED_LOW_PRIORITY
    decision = controller.admit(
        task_id="background-task",
        tenant_id="tenant-1",
        active=1,
        queued=9,
        ready=0,
        scheduling_class=TaskSchedulingClass.BACKGROUND,
        queue_wait_p95_ms=80,
        queue_wait_p99_ms=200,
    )
    assert not decision.allowed
    assert decision.reason_code is CapacityReasonCode.BACKPRESSURE
    snapshot = controller.snapshot(
        task_active=1,
        task_queued=9,
        environment_ready=0,
    )
    assert snapshot.backpressure is not None
    assert "completion_rate_per_second" in snapshot.metrics
