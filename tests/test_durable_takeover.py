"""Durable task locator, takeover and versioned event projection tests."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.durable_execution import TakeoverMode, TakeoverOutcome
from krelcode.contracts.runtime_state import RuntimeCheckpointRef
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.task_lifecycle import RuntimeStateCommit, TaskContinuation
from krelcode.contracts.side_effects import SideEffectStatus, TaskSideEffectRecord
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.durable_recovery import DurableTaskLocator, DurableTaskTakeoverCoordinator
from krelcode.scheduling.runtime.execution.task_events import LocalTaskEventJournal
from krelcode.state.storage.durable_execution_metrics_store import LocalDurableExecutionMetricsStore
from krelcode.state.storage.execution_fence_store import LocalExecutionFenceStore
from krelcode.state.storage.recovery_bundle_store import LocalTaskRecoveryBundleStore
from krelcode.state.storage.state_pointer_store import LocalStatePointerStore


def _task(task_id: str) -> RuntimeTask:
    return RuntimeTask(
        task_id=task_id,
        turn_id=f"turn-{task_id}",
        message="durable task",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="durable task",
        ),
    )


class _BlockingExecutor(RuntimeTaskExecutorPort):
    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def execute(self, task: RuntimeTask) -> str:
        self.started.set()
        await asyncio.sleep(30)
        return "never"


class _ImmediateExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        await asyncio.sleep(0)
        return f"done:{task.task_id}"


def test_durable_locator_uses_pointer_bundle_and_event_cursor(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        state_path = tmp_path / "tasks.json"
        pointers = LocalStatePointerStore(tmp_path / "pointers.json")
        bundles = LocalTaskRecoveryBundleStore(tmp_path / "bundles")
        runtime = LocalTaskRuntime(
            state_path=state_path,
            state_pointer_store=pointers,
            recovery_bundle_store=bundles,
        )
        executor = _BlockingExecutor()
        handle = runtime.submit(_task("locator-task"), executor)
        await executor.started.wait()
        await runtime.pause(handle.task_id)
        checkpoint = runtime.request_checkpoint(
            handle.task_id,
            "manual",
            reason="locator test",
        )
        assert checkpoint is not None
        location = DurableTaskLocator(runtime).resolve(handle.task_id)
        assert location.state_available
        assert location.bundle_available
        assert location.latest_bundle_id
        assert location.latest_checkpoint_id == checkpoint.checkpoint_id
        assert location.event_cursor.sequence > 0
        assert location.worker_id
        assert location.trusted

    asyncio.run(scenario())


def test_takeover_coordinator_recovers_from_bundle_fallback(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        state_path = tmp_path / "tasks.json"
        pointers = LocalStatePointerStore(tmp_path / "pointers.json")
        bundles = LocalTaskRecoveryBundleStore(tmp_path / "bundles")
        fences = LocalExecutionFenceStore(tmp_path / "fences.json")
        metrics = LocalDurableExecutionMetricsStore(
            tmp_path / "durable-metrics.json")
        runtime = LocalTaskRuntime(
            state_path=state_path,
            state_pointer_store=pointers,
            recovery_bundle_store=bundles,
            fence_store=fences,
        )
        executor = _BlockingExecutor()
        handle = runtime.submit(_task("takeover-task"), executor)
        await executor.started.wait()
        await runtime.pause(handle.task_id)
        checkpoint = runtime.request_checkpoint(
            handle.task_id,
            "manual",
            reason="before takeover",
        )
        assert checkpoint is not None
        await runtime.close()
        state_path.unlink()

        restarted = LocalTaskRuntime(
            state_path=state_path,
            autoload=False,
            state_pointer_store=pointers,
            recovery_bundle_store=bundles,
            fence_store=fences,
        )
        coordinator = DurableTaskTakeoverCoordinator(
            restarted,
            metrics_store=metrics,
            owner_id="replacement-worker",
        )
        result = await coordinator.takeover(
            handle.task_id,
            _ImmediateExecutor(),
            mode=TakeoverMode.HANDOFF,
            reason="test handoff",
        )
        assert result.outcome is TakeoverOutcome.SUCCESS
        assert result.resumed_from == "recovery_bundle"
        assert result.decision_allowed
        assert await restarted.wait(handle.task_id) == "done:takeover-task"
        aggregate = metrics.aggregate(handle.task_id)
        assert aggregate["takeover_attempts"] == 1
        assert aggregate["takeover_successes"] == 1
        assert aggregate["recovery_bundle_fallbacks"] == 1

    asyncio.run(scenario())


def test_takeover_conflict_does_not_replace_active_owner(
    tmp_path: Path,
) -> None:
    store = LocalExecutionFenceStore(tmp_path / "fences.json")
    first = store.acquire(
        task_id="task-1",
        workspace_id="workspace-1",
        owner_id="worker-1",
        lease_id="lease-1",
        ttl_seconds=30,
    )
    from krelcode.contracts.execution_fence import ExecutionFenceAcquireMode
    from krelcode.state.storage.execution_fence_store import FenceConflictError

    try:
        store.acquire(
            task_id="task-1",
            workspace_id="workspace-1",
            owner_id="worker-2",
            lease_id="lease-2",
            ttl_seconds=30,
            mode=ExecutionFenceAcquireMode.HANDOFF,
            expected_execution_epoch=first.execution_epoch,
            expected_owner_id="wrong-owner",
        )
    except FenceConflictError:
        pass
    else:
        raise AssertionError("handoff should reject the wrong owner")
    assert store.validate(
        "task-1",
        fence_token=first.fence_token,
        execution_epoch=first.execution_epoch,
    )


def test_versioned_state_patch_replays_non_status_fields(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        state_path = tmp_path / "tasks.json"
        runtime = LocalTaskRuntime(state_path=state_path)
        handle = runtime.submit(_task("patch-task"), _ImmediateExecutor())
        await handle.wait()
        before = runtime.inspect(handle.task_id)
        await runtime.close()
        continuation = TaskContinuation(
            objective="patched continuation",
            next_step_brief="verify patch",
        )
        effect = TaskSideEffectRecord(
            effect_id="effect-1",
            task_id=handle.task_id,
            kind="external_state",
            resource="release-1",
            status=SideEffectStatus.UNKNOWN,
            external_object_id="release-1",
            external_system="release-service",
        )
        checkpoint = RuntimeCheckpointRef(
            checkpoint_id="patch-checkpoint",
            kind="runtime",
            task_id=handle.task_id,
            safe_to_resume=False,
        )
        commit = RuntimeStateCommit(
            commit_id="commit-patch",
            task_id=handle.task_id,
            expected_state_sequence=before.sequence,
            resulting_state_sequence=before.sequence + 1,
            event_id="event-patch",
            event_sequence=before.event_cursor.sequence + 1,
            state_patch_version=1,
            state_patch={
                "status": before.status.value,
                "side_effects": [effect.to_dict()],
                "continuation_revision": continuation.to_dict(),
                "workspace_generation": 3,
                "workspace_snapshot_id": "snapshot-3",
                "artifact_refs": ["artifact-1"],
                "evidence_refs": ["evidence-1"],
                "checkpoint_ref": {
                    "checkpoint_id": checkpoint.checkpoint_id,
                    "kind": checkpoint.kind,
                    "task_id": checkpoint.task_id,
                    "safe_to_resume": checkpoint.safe_to_resume,
                },
            },
        )
        journal = LocalTaskEventJournal(
            state_path.with_name(state_path.name + ".events.jsonl"))
        journal.append(
            handle.task_id,
            {"_runtime_commit": commit.to_dict()},
            event_type="state_patch",
            event_id=commit.event_id,
        )
        restored = LocalTaskRuntime(state_path=state_path)
        state = restored.inspect(handle.task_id)
        assert state.side_effects[0].effect_id == "effect-1"
        assert state.continuation is not None
        assert state.continuation.next_step_brief == "verify patch"
        assert state.workspace_generation == 3
        assert state.workspace_snapshot_id == "snapshot-3"
        assert state.artifact_refs == ("artifact-1",)
        assert state.evidence_refs == ("evidence-1",)
        assert state.checkpoint is not None
        assert state.checkpoint.checkpoint_id == "patch-checkpoint"

    asyncio.run(scenario())
