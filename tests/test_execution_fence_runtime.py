"""Execution fences, fenced state commits, heartbeat and recovery probes."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from pathlib import Path

import pytest

from krelcode.decision.agent.turn.tool.action_plane import execution_fence_violation
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.external_state import (
    ExternalObjectObservation,
    ExternalObjectRef,
    ExternalObjectState,
)
from krelcode.contracts.execution_fence import ExecutionFenceAcquireMode
from krelcode.contracts.runtime_state import RuntimeTaskState, RuntimeTaskStatus
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeSnapshot, RuntimeTaskExecutorPort
from krelcode.contracts.task_lifecycle import TaskContinuation, TaskErrorClass, TaskRecoveryDecision
from krelcode.contracts.task_lifecycle_derivation import classify_task_error
from krelcode.contracts.side_effects import SideEffectStatus, TaskSideEffectRecord
from krelcode.contracts.tool import SideEffectKind, ToolContext
from krelcode.contracts.tool_execution import (
    ActionRequest,
    ActionReversibility,
)
from krelcode.scheduling.runtime.execution.recovery_control import reconcile_authoritative_side_effects
from krelcode.scheduling.runtime.execution.task_runtime import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.task_state_store import commit_runtime_task_payload, load_runtime_task_records
from krelcode.state.storage.execution_fence_store import FenceConflictError, LocalExecutionFenceStore


def _task(task_id: str = "fence-task") -> RuntimeTask:
    return RuntimeTask(
        task_id=task_id,
        turn_id=f"turn-{task_id}",
        message="fence runtime test",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="fence runtime test",
        ),
        continuation=TaskContinuation(
            objective="fence runtime test",
            recovery_checkpoint_id="ctx-fence",
        ),
    )


def test_execution_fence_store_is_monotonic_and_rejects_stale_tokens(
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
    with pytest.raises(FenceConflictError):
        store.acquire(
            task_id="task-1",
            workspace_id="workspace-1",
            owner_id="worker-2",
            lease_id="lease-2",
            ttl_seconds=30,
        )
    second = store.acquire(
        task_id="task-1",
        workspace_id="workspace-1",
        owner_id="worker-2",
        lease_id="lease-2",
        ttl_seconds=30,
        mode=ExecutionFenceAcquireMode.FORCE_PREEMPT,
    )

    assert second.execution_epoch == first.execution_epoch + 1
    assert not store.validate(
        "task-1",
        fence_token=first.fence_token,
        execution_epoch=first.execution_epoch,
    )
    assert store.validate(
        "task-1",
        fence_token=second.fence_token,
        execution_epoch=second.execution_epoch,
    )
    renewed = store.heartbeat(
        "task-1",
        fence_token=second.fence_token,
        ttl_seconds=30,
    )
    assert renewed.heartbeat_at >= second.heartbeat_at
    assert store.revoke("task-1", fence_token=second.fence_token)
    assert not store.validate(
        "task-1",
        fence_token=second.fence_token,
        execution_epoch=second.execution_epoch,
    )


def test_state_commit_rejects_sequence_cas_conflict(tmp_path: Path) -> None:
    path = tmp_path / "tasks.json"
    task = _task()
    state = RuntimeTaskState(
        task_id=task.task_id,
        turn_id=task.turn_id,
        status=RuntimeTaskStatus.INTERRUPTED,
        sequence=2,
        updated_at=1.0,
    )

    first = commit_runtime_task_payload(
        path,
        owner="worker-1",
        task_specs={task.task_id: task},
        states={task.task_id: state},
        expected_sequences={task.task_id: 0},
        redactor=None,
    )
    conflict = commit_runtime_task_payload(
        path,
        owner="worker-2",
        task_specs={task.task_id: task},
        states={task.task_id: state},
        expected_sequences={task.task_id: 1},
        redactor=None,
    )

    assert first == ""
    assert conflict.startswith("state_cas_conflict:")
    _, states, _ = load_runtime_task_records(path)
    assert states[task.task_id].sequence == 2


def test_fence_expired_takeover_requires_expiry(tmp_path: Path) -> None:
    store = LocalExecutionFenceStore(tmp_path / "fences.json")
    first = store.acquire(
        task_id="task-expired",
        workspace_id="workspace-1",
        owner_id="worker-1",
        lease_id="lease-1",
        ttl_seconds=1,
    )
    with pytest.raises(FenceConflictError):
        store.acquire(
            task_id="task-expired",
            workspace_id="workspace-1",
            owner_id="worker-2",
            lease_id="lease-2",
            ttl_seconds=30,
            mode=ExecutionFenceAcquireMode.TAKEOVER_EXPIRED,
        )
    time.sleep(1.01)
    second = store.acquire(
        task_id="task-expired",
        workspace_id="workspace-1",
        owner_id="worker-2",
        lease_id="lease-2",
        ttl_seconds=30,
        mode=ExecutionFenceAcquireMode.TAKEOVER_EXPIRED,
    )
    assert second.execution_epoch == first.execution_epoch + 1


def test_mutating_action_requires_a_live_execution_fence() -> None:
    action = ActionRequest(
        action_id="action-1",
        capability_id="write_file",
        task_id="task-1",
        side_effect=SideEffectKind.FILE_MUTATION,
        reversibility=ActionReversibility.COMPENSABLE,
    )
    def fence(valid: bool):
        def validate(task_id, *, execution_epoch, fence_token, workspace_id=""):
            return valid
        return validate

    stale = ToolContext(
        workspace_root=Path("."),
        runtime=RuntimeSnapshot(
            workspace_id="workspace-1",
            execution_epoch=2,
            fence_token="fence-old",
            execution_fence_validator=fence(False),
        ),
    )
    live = replace(
        stale,
        runtime=replace(
            stale.runtime,
            execution_fence_validator=fence(True),
        ),
    )

    assert "stale" in execution_fence_violation(stale, action)
    assert execution_fence_violation(live, action) == ""


def test_runtime_heartbeat_renews_lease_and_records_trace(
    tmp_path: Path,
) -> None:
    class SlowExecutor(RuntimeTaskExecutorPort):
        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def execute(self, task: RuntimeTask) -> str:
            self.started.set()
            await asyncio.sleep(2)
            return "done"

    async def scenario() -> None:
        store = LocalExecutionFenceStore(tmp_path / "fences.json")
        runtime = LocalTaskRuntime(
            lease_seconds=0.3,
            heartbeat_interval_seconds=0.02,
            fence_store=store,
        )
        executor = SlowExecutor()
        handle = runtime.submit(_task(), executor)
        await executor.started.wait()
        before = runtime.inspect(handle.task_id)
        await asyncio.sleep(0.08)
        after = runtime.inspect(handle.task_id)
        assert after.heartbeat_at > before.heartbeat_at
        assert after.lease is not None
        assert after.lease.expires_at > before.lease.expires_at
        await runtime.heartbeat(handle.task_id)
        assert await runtime.cancel(handle.task_id)
        event_types = {
            str(item.get("event_type") or "")
            for item in runtime.read_events(handle.task_id)
        }
        assert "execution_fence_acquired" in event_types
        assert "lease_renewed" in event_types
        assert "lease_heartbeat" in event_types
        await runtime.close()

    asyncio.run(scenario())


def test_storage_failure_enters_waiting_storage_without_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Executor(RuntimeTaskExecutorPort):
        def __init__(self) -> None:
            self.called = False

        async def execute(self, task: RuntimeTask) -> str:
            self.called = True
            return "unexpected"

    async def scenario() -> None:
        monkeypatch.setattr(
            "krelcode.scheduling.runtime.execution.task_runtime_persistence."
            "commit_runtime_task_payload",
            lambda *_args, **_kwargs: "disk unavailable",
        )
        runtime = LocalTaskRuntime(state_path=tmp_path / "tasks.json")
        executor = Executor()
        handle = runtime.submit(_task("storage-task"), executor)
        await asyncio.sleep(0)
        state = runtime.inspect(handle.task_id)
        assert state.status is RuntimeTaskStatus.WAITING_STORAGE
        assert state.error_info is not None
        assert state.error_info.category is TaskErrorClass.STORAGE
        assert executor.called is False

    asyncio.run(scenario())


def test_authoritative_query_resolves_external_side_effect() -> None:
    class Query:
        async def query(
            self,
            ref: ExternalObjectRef,
        ) -> ExternalObjectObservation:
            return ExternalObjectObservation(
                ref=ref,
                state=ExternalObjectState.APPLIED,
                authoritative=True,
                version="7",
                evidence={"status": "published"},
            )

    async def scenario() -> None:
        class Executor(RuntimeTaskExecutorPort):
            async def execute(self, task: RuntimeTask) -> str:
                return "done"

        runtime = LocalTaskRuntime()
        runtime.authoritative_query = Query()
        handle = runtime.submit(_task("external-task"), Executor())
        await handle.wait()
        runtime.record_side_effect(
            handle.task_id,
            TaskSideEffectRecord(
                effect_id="effect-publish",
                task_id=handle.task_id,
                kind="external_state",
                resource="release:42",
                status=SideEffectStatus.UNKNOWN,
                external_object_id="release-42",
                external_object_type="release",
                external_system="release-service",
                authoritative_query={"operation": "get_release"},
            ),
        )
        state, checks = await reconcile_authoritative_side_effects(
            runtime,
            handle.task_id,
            runtime.inspect(handle.task_id),
        )
        effect = state.side_effects[0]
        assert checks[0].passed
        assert effect.status is SideEffectStatus.COMMITTED
        assert effect.preflight["confirmed"] is True
        assert effect.authoritative_result["state"] == "applied"

    asyncio.run(scenario())


def test_recovery_uses_fence_before_verifier_and_runs_execution_probe(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "tasks.json"
    store = LocalExecutionFenceStore(tmp_path / "fences.json")

    class Recorder:
        def __init__(self) -> None:
            self.persisted_token = ""
            self.runtime: LocalTaskRuntime | None = None

        async def verify(self, task, state, continuation):
            _, states, _ = load_runtime_task_records(state_path)
            self.persisted_token = states[task.task_id].fence_token
            assert (
                self.runtime.inspect(task.task_id).fence_token
                == self.persisted_token
            )
            return TaskRecoveryDecision(
                allowed=True,
                continuation=continuation,
            )

        async def probe_recovery(self, task, state):
            return {
                "passed": True,
                "evidence": {"executable": True},
            }

    class SlowExecutor(RuntimeTaskExecutorPort):
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.probed = False

        async def execute(self, task: RuntimeTask) -> str:
            self.started.set()
            await asyncio.sleep(2)
            return "never"

        async def probe_recovery(self, task, state):
            self.probed = True
            return {
                "passed": True,
                "evidence": {"executor": "slow"},
            }

    class RecoveryExecutor(SlowExecutor):
        async def execute(self, task: RuntimeTask) -> str:
            return "recovered"

    async def scenario() -> None:
        verifier = Recorder()
        runtime = LocalTaskRuntime(
            state_path=state_path,
            fence_store=store,
            recovery_verifier=verifier,
        )
        verifier.runtime = runtime
        executor = SlowExecutor()
        handle = runtime.submit(_task("recovery-fence"), executor)
        await executor.started.wait()
        assert await runtime.pause(handle.task_id)
        recovered = await runtime.recover(
            handle.task_id,
            RecoveryExecutor(),
        )
        assert await recovered.wait() == "recovered"
        assert verifier.persisted_token
        event_types = {
            str(item.get("event_type") or "")
            for item in runtime.read_events(handle.task_id)
        }
        assert "recovery_fence_acquired" in event_types
        assert "recovery_execution_probe" in event_types
        assert "recovery_resumed" in event_types

    asyncio.run(scenario())


def test_recovery_rejects_stale_handoff_fence(tmp_path: Path) -> None:
    class SlowExecutor(RuntimeTaskExecutorPort):
        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def execute(self, task: RuntimeTask) -> str:
            self.started.set()
            await asyncio.sleep(30)
            return "never"

    async def scenario() -> None:
        store = LocalExecutionFenceStore(tmp_path / "fences.json")
        runtime = LocalTaskRuntime(
            state_path=tmp_path / "tasks.json",
            fence_store=store,
        )
        executor = SlowExecutor()
        handle = runtime.submit(_task("stale-recovery"), executor)
        await executor.started.wait()
        stale = store.get(handle.task_id)
        assert stale is not None
        assert await runtime.pause(handle.task_id)
        replacement = store.acquire(
            task_id=handle.task_id,
            workspace_id=stale.workspace_id,
            owner_id="recovery-owner",
            lease_id="recovery-lease",
            ttl_seconds=30,
            mode=ExecutionFenceAcquireMode.FORCE_PREEMPT,
        )
        assert replacement.execution_epoch > stale.execution_epoch
        with pytest.raises(FenceConflictError):
            await runtime.recover(
                handle.task_id,
                executor,
                fence=stale,
            )

    asyncio.run(scenario())


def test_local_recovery_rotates_fence_without_fence_store() -> None:
    class SlowExecutor(RuntimeTaskExecutorPort):
        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def execute(self, task: RuntimeTask) -> str:
            self.started.set()
            await asyncio.sleep(30)
            return "never"

    class RecoveryExecutor(RuntimeTaskExecutorPort):
        async def execute(self, task: RuntimeTask) -> str:
            return "recovered"

    async def scenario() -> None:
        runtime = LocalTaskRuntime()
        executor = SlowExecutor()
        handle = runtime.submit(_task("local-recovery"), executor)
        await executor.started.wait()
        before = runtime.inspect(handle.task_id)
        assert await runtime.pause(handle.task_id)
        recovered = await runtime.recover(
            handle.task_id,
            RecoveryExecutor(),
        )
        assert await recovered.wait() == "recovered"
        after = runtime.inspect(handle.task_id)
        assert after.execution_epoch > before.execution_epoch
        assert after.fence_token
        assert after.fence_token != before.fence_token

    asyncio.run(scenario())


def test_storage_failure_is_classified_as_storage_error() -> None:
    info = classify_task_error(OSError("read-only filesystem"))
    assert info.category is TaskErrorClass.STORAGE
