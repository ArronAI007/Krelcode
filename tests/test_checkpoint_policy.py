"""Checkpoint policy, metrics, recovery bundle and retention tests."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.checkpoint import (
    CheckpointMetrics,
    CheckpointPolicy,
    CheckpointRetentionPolicy,
    CheckpointTrigger,
    RecoveryObjective,
)
from krelcode.contracts.checkpoint_derivation import decide_incremental_checkpoint
from krelcode.contracts.runtime_state import TaskRecoveryBundle
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.task_lifecycle import TaskEventCursor
from krelcode.contracts.side_effects import SideEffectStatus
from krelcode.contracts.state_pointers import ObjectReference
from krelcode.contracts.waiting import WaitRecord
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.core.messages import Message, ToolCall
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.state.storage.checkpoint_metrics_store import LocalCheckpointMetricsStore
from krelcode.state.storage.recovery_bundle_store import LocalTaskRecoveryBundleStore
from krelcode.state.storage.object_references import LocalObjectReferenceRegistry
from krelcode.state.storage.wait_store import LocalWaitRecordStore
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.builtin.write_file import WriteFileTool
from krelcode.execution.tools.registry import ToolRegistry


def _task(task_id: str, *, parent_task_id: str = "") -> RuntimeTask:
    return RuntimeTask(
        task_id=task_id,
        turn_id=f"turn-{task_id}",
        parent_task_id=parent_task_id,
        message="checkpoint task",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="checkpoint task",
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


def _bundle(
    bundle_id: str,
    *,
    task_id: str = "task-1",
    created_at: float = 0.0,
    status: str = SideEffectStatus.COMMITTED.value,
) -> TaskRecoveryBundle:
    return TaskRecoveryBundle(
        bundle_id=bundle_id,
        task_id=task_id,
        checkpoint_id=f"checkpoint-{bundle_id}",
        state_sequence=1,
        event_cursor=TaskEventCursor(),
        task_status="interrupted",
        side_effect_statuses=({"status": status},),
        created_at=created_at,
    )


def test_checkpoint_policy_forced_trigger_and_recovery_objective() -> None:
    policy = CheckpointPolicy()
    decision = policy.decide(
        trigger=CheckpointTrigger.SIDE_EFFECT_BEFORE,
        now=100.0,
        last_checkpoint_at=99.0,
        last_checkpoint_event_sequence=10,
        current_event_sequence=11,
    )
    assert decision.should_checkpoint
    assert decision.required
    objective = RecoveryObjective(
        max_checkpoint_lag_events=5,
        max_unknown_side_effects=0,
    ).evaluate(
        state_lag_seconds=0.0,
        context_lag_seconds=10.0,
        workspace_lag_seconds=1.0,
        checkpoint_lag_events=8,
        unknown_side_effects=1,
    )
    assert not objective.passed
    assert not objective.checks["checkpoint_event_lag"]
    assert not objective.checks["unknown_side_effects"]


def test_checkpoint_request_includes_children_waits_and_metrics(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        bundles = LocalTaskRecoveryBundleStore(tmp_path / "bundles")
        metrics = LocalCheckpointMetricsStore(tmp_path / "metrics.json")
        waits = LocalWaitRecordStore(tmp_path / "waits.json")
        runtime = LocalTaskRuntime(
            state_path=tmp_path / "tasks.json",
            recovery_bundle_store=bundles,
            checkpoint_metrics_store=metrics,
        )
        runtime.wait_store = waits
        parent = runtime.submit(_task("parent"), _BlockingExecutor())
        child_executor = _BlockingExecutor()
        child = runtime.submit(
            _task("child", parent_task_id=parent.task_id),
            child_executor,
        )
        await child_executor.started.wait()
        waits.create(WaitRecord(
            wait_id="wait-1",
            task_id=parent.task_id,
            kind="approval",
            reason="approve",
        ))

        checkpoint = runtime.request_checkpoint(
            parent.task_id,
            CheckpointTrigger.APPROVAL,
            reason="approval boundary",
        )
        assert checkpoint is not None
        bundle = bundles.latest_for_task(parent.task_id)
        assert bundle is not None
        assert bundle.task_spec_payload["task_id"] == parent.task_id
        assert bundle.child_tasks
        assert bundle.child_tasks[0]["state"]["task_id"] == child.task_id
        assert bundle.wait_records[0]["wait_id"] == "wait-1"
        summary = metrics.summary(parent.task_id)
        assert summary.sample_count == 1
        assert summary.average_size_bytes > 0
        await runtime.cancel(child.task_id)
        await runtime.cancel(parent.task_id)

    asyncio.run(scenario())


def test_recover_from_bundle_rebuilds_missing_task_state(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        state_path = tmp_path / "tasks.json"
        bundles = LocalTaskRecoveryBundleStore(tmp_path / "bundles")
        metrics = LocalCheckpointMetricsStore(tmp_path / "metrics.json")
        runtime = LocalTaskRuntime(
            state_path=state_path,
            recovery_bundle_store=bundles,
            checkpoint_metrics_store=metrics,
        )
        executor = _BlockingExecutor()
        handle = runtime.submit(_task("restore-bundle"), executor)
        await executor.started.wait()
        await runtime.pause(handle.task_id)
        checkpoint = runtime.request_checkpoint(
            handle.task_id,
            CheckpointTrigger.MANUAL,
            reason="test restore",
        )
        assert checkpoint is not None
        bundle_id = checkpoint.metadata["recovery_bundle_id"]
        state_path.unlink()

        restored = LocalTaskRuntime(
            state_path=state_path,
            autoload=False,
            recovery_bundle_store=bundles,
            checkpoint_metrics_store=metrics,
        )
        recovered = await restored.recover_from_bundle(
            str(bundle_id),
            _ImmediateExecutor(),
        )
        assert await recovered.wait() == "done:restore-bundle"
        assert restored.inspect(handle.task_id).status.value == "completed"
        summary = metrics.summary(handle.task_id)
        assert any(
            item.restore_duration_ms > 0
            for item in metrics.list_for_task(handle.task_id)
        )
        assert summary.sample_count >= 1

    asyncio.run(scenario())


def test_recovery_bundle_prune_protects_recent_safe_and_explicit_refs(
    tmp_path: Path,
) -> None:
    store = LocalTaskRecoveryBundleStore(tmp_path / "bundles")
    now = time.time()
    for index in range(5):
        store.record(_bundle(
            f"bundle-{index}",
            created_at=now - 100 + index,
            status=(
                SideEffectStatus.UNKNOWN.value
                if index == 1 else SideEffectStatus.COMMITTED.value
            ),
        ))
    result = store.prune(
        "task-1",
        CheckpointRetentionPolicy(
            retain_last=1,
            retain_safe_checkpoints=2,
            retain_seconds=0,
            retain_unknown_side_effects=True,
        ),
        protected_ids=("bundle-0",),
    )
    assert "bundle-4" in result.protected_ids
    assert "bundle-3" in result.protected_ids
    assert "bundle-1" in result.protected_ids
    assert "bundle-2" in result.deleted_ids
    assert store.load("bundle-2") is None


def test_runtime_prune_protects_strong_references(tmp_path: Path) -> None:
    bundles = LocalTaskRecoveryBundleStore(tmp_path / "bundles")
    references = LocalObjectReferenceRegistry(tmp_path / "references.json")
    now = time.time()
    for index in range(3):
        bundles.record(_bundle(
            f"bundle-{index}",
            created_at=now - 100 + index,
        ))
    references.add(ObjectReference(
        reference_id="",
        source_object_id="evaluation-1",
        target_object_id="bundle-0",
        reference_type="evaluation_checkpoint",
        strong=True,
    ))
    runtime = LocalTaskRuntime(
        recovery_bundle_store=bundles,
        checkpoint_policy=CheckpointPolicy(
            retention=CheckpointRetentionPolicy(
                retain_last=1,
                retain_safe_checkpoints=1,
                retain_seconds=0,
                retain_unknown_side_effects=False,
            )
        ),
    )
    runtime.object_reference_registry = references
    result = runtime.prune_recovery_bundles("task-1")
    assert "bundle-0" in result.protected_ids
    assert bundles.load("bundle-0") is not None


def test_side_effect_boundaries_create_checkpoints(tmp_path: Path) -> None:
    async def scenario() -> None:
        bundles = LocalTaskRecoveryBundleStore(tmp_path / "bundles")
        metrics = LocalCheckpointMetricsStore(tmp_path / "metrics.json")
        runtime = LocalTaskRuntime(
            recovery_bundle_store=bundles,
            checkpoint_metrics_store=metrics,
        )
        loop = AgentLoop(
            llm=MockProvider(scripted=[
                Message.assistant(tool_calls=[
                    ToolCall(
                        "write-checkpoint",
                        "write_file",
                        {"path": "checkpoint.txt", "content": "ok"},
                    ),
                ]),
                "done",
            ]),
            registry=ToolRegistry([WriteFileTool()]),
            tool_context=ToolContext(
                workspace_root=tmp_path,
                sandbox_enabled=False,
            ),
            policy=AllowAllPolicy(),
            system_prompt="SYS",
        )
        facade = AgentRuntime(loop, task_runtime=runtime)
        query = facade.start_query(
            "write checkpoint file",
            task_id="side-effect-checkpoint",
        )
        assert await query.wait() == "done"
        triggers = {
            item.trigger.value
            for item in metrics.list_for_task(query.task_id)
        }
        assert "side_effect_before" in triggers
        assert "side_effect_after" in triggers

    asyncio.run(scenario())


def test_incremental_checkpoint_decision_requires_real_pressure(
    tmp_path: Path,
) -> None:
    policy = CheckpointPolicy(
        incremental_min_samples=5,
        incremental_size_threshold_bytes=1_000,
        incremental_write_threshold_ms=10.0,
        incremental_restore_threshold_ms=20.0,
    )
    metrics = LocalCheckpointMetricsStore(tmp_path / "metrics.json")
    for index in range(5):
        metrics.record(CheckpointMetrics(
            task_id="task-1",
            checkpoint_id=f"checkpoint-{index}",
            bundle_id=f"bundle-{index}",
            trigger="manual",
            size_bytes=2_000,
            write_duration_ms=15.0,
            restore_duration_ms=25.0,
        ))
    decision = decide_incremental_checkpoint(
        metrics.summary("task-1"),
        policy,
    )
    assert decision.enabled
    assert "exceed" in decision.reason
