"""Pending wait recovery gates, wake idempotency and HITL metrics."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from krelcode.contracts.approval_case import ApprovalCase, ApprovalCaseStatus
from krelcode.contracts.approval_wake import ApprovalWakePayload
from krelcode.contracts.approvals import (
    ActionApprovalRequest,
    ActionPreview,
    ApprovalGrant,
    ApprovalScope,
)
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.checkpoint import CheckpointTrigger
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.waiting import (
    WaitExecutionStrategy,
    WaitRecord,
    WaitRecordStatus,
    WakeEvent,
    WakeStatus,
)
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.contracts.hitl_metrics import build_hitl_metrics
from krelcode.scheduling.runtime.execution.wait_gate import PendingWaitGateAction, evaluate_pending_wait_gate
from krelcode.state.storage.wait_store import LocalWaitRecordStore
from krelcode.state.storage.wake_store import LocalWakeInbox, WakeInboxConflict


def _task(task_id: str) -> RuntimeTask:
    return RuntimeTask(
        task_id=task_id,
        turn_id=f"turn-{task_id}",
        message="HITL task",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="HITL task",
        ),
        resume_on_restart=True,
    )


def _approval_fixture() -> tuple[
    ApprovalCase,
    WaitRecord,
    ApprovalWakePayload,
]:
    expires_at = time.time() + 3_600
    request = ActionApprovalRequest(
        request_id="approval-1",
        action_id="action-1",
        tool_name="deploy",
        purpose="deploy release",
        preview=ActionPreview(
            preview_id="preview-1",
            action_id="action-1",
            summary="deploy release v1",
            arguments_digest="a" * 64,
        ),
        task_id="hitl-task",
        expires_at=expires_at,
    )
    grant = ApprovalGrant(
        grant_id="grant-1",
        request_id=request.request_id,
        action_id=request.action_id,
        approver_id="reviewer-1",
        preview_id=request.preview.preview_id,
        arguments_digest=request.preview.arguments_digest,
        scope=ApprovalScope.ONCE,
        expires_at=expires_at,
    )
    wait = WaitRecord(
        wait_id="wait-1",
        task_id="hitl-task",
        kind="approval",
        resume_token="approval-1",
        approval_case_id="approval-1",
    )
    case = ApprovalCase(
        case_id="approval-1",
        request=request,
        status=ApprovalCaseStatus.APPROVED,
        grant=grant,
        wait_id=wait.wait_id,
        expires_at=expires_at,
    )
    payload = ApprovalWakePayload.from_case(
        case,
        wait_id=wait.wait_id,
        decision="approve",
        approver="reviewer-1",
        event_id="wake-1",
        decided_at=time.time(),
    )
    return case, wait, payload


def test_wake_inbox_is_idempotent_and_rejects_identity_conflicts(
    tmp_path: Path,
) -> None:
    inbox = LocalWakeInbox(tmp_path / "wake.json")
    event = WakeEvent(
        event_id="wake-1",
        task_id="task-1",
        source="external_message",
        event_type="user_input",
        payload={"content": "hello"},
    )
    assert inbox.enqueue(event) == event
    delivered = inbox.mark_delivered(event.event_id)
    assert delivered is not None
    assert delivered.status is WakeStatus.DELIVERED
    duplicate = WakeEvent(
        event_id="wake-1",
        task_id="task-1",
        source="external_message",
        event_type="user_input",
        payload={"content": "hello"},
    )
    assert inbox.enqueue(duplicate).status is WakeStatus.DELIVERED
    reloaded = LocalWakeInbox(tmp_path / "wake.json")
    assert reloaded.enqueue(duplicate).status is WakeStatus.DELIVERED
    with pytest.raises(WakeInboxConflict):
        inbox.enqueue(WakeEvent(
            event_id="wake-1",
            task_id="task-1",
            source="external_message",
            event_type="user_input",
            payload={"content": "changed"},
        ))


def test_typed_approval_wake_validates_existing_case_and_grant() -> None:
    case, wait, payload = _approval_fixture()
    assert payload.validate(case=case, wait=wait, now=6.0) == ()
    tampered = ApprovalWakePayload.from_mapping({
        **payload.to_mapping(),
        "grant_digest": "0" * 64,
    })
    errors = tampered.validate(case=case, wait=wait, now=6.0)
    assert "approval grant digest 不匹配" in errors


def test_pending_wait_gate_holds_until_matching_wake() -> None:
    case, wait, payload = _approval_fixture()
    state = SimpleNamespace(
        task_id="hitl-task",
        wait_kind="approval",
        wait_reason="approval required",
        resume_token=wait.resume_token,
    )
    waits = SimpleNamespace(find_pending=lambda **_kwargs: (wait,))
    cases = SimpleNamespace(get=lambda case_id: case)
    hold = evaluate_pending_wait_gate(
        state=state,
        wait_store=waits,
        approval_case_store=cases,
    )
    assert hold.action is PendingWaitGateAction.HOLD
    wake = WakeEvent(
        event_id=payload.event_id,
        task_id=payload.task_id,
        source="business_event",
        wait_id=wait.wait_id,
        resume_token=wait.resume_token,
        event_type="approval",
        payload=payload.to_mapping(),
    )
    resumed = evaluate_pending_wait_gate(
        state=state,
        wait_store=waits,
        approval_case_store=cases,
        wake_event=wake,
        allow_resume=True,
        now=6.0,
    )
    assert resumed.action is PendingWaitGateAction.RESUME


def test_pending_approval_without_durable_case_fails_closed() -> None:
    wait = WaitRecord(
        wait_id="wait-approval",
        task_id="hitl-task",
        kind="approval",
        resume_token="approval-1",
        approval_case_id="approval-1",
    )
    decision = evaluate_pending_wait_gate(
        state=SimpleNamespace(
            task_id="hitl-task",
            wait_kind="approval",
            wait_reason="approval required",
            resume_token=wait.resume_token,
        ),
        wait_store=SimpleNamespace(
            find_pending=lambda **_kwargs: (wait,)),
        approval_case_store=None,
    )
    assert decision.action is PendingWaitGateAction.BLOCK
    assert any(
        check.code == "wait.approval_case" and not check.passed
        for check in decision.checks
    )


def test_rebuild_restores_pending_wait_without_dispatching(
    tmp_path: Path,
) -> None:
    class BlockingExecutor(RuntimeTaskExecutorPort):
        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def execute(self, task: RuntimeTask) -> str:
            self.started.set()
            await asyncio.sleep(30)
            return "never"

    class RecordingExecutor(RuntimeTaskExecutorPort):
        def __init__(self) -> None:
            self.called = False

        async def execute(self, task: RuntimeTask) -> str:
            self.called = True
            return "resumed"

    async def scenario() -> None:
        state_path = tmp_path / "tasks.json"
        wait_store = LocalWaitRecordStore(tmp_path / "waits.json")
        runtime = LocalTaskRuntime(
            state_path=state_path,
            wait_store=wait_store,
        )
        blocking = BlockingExecutor()
        handle = runtime.submit(_task("hitl-task"), blocking)
        await blocking.started.wait()
        checkpoint = runtime.request_checkpoint(
            handle.task_id,
            CheckpointTrigger.APPROVAL,
            reason="waiting for user",
        )
        assert checkpoint is not None
        wait = wait_store.create(WaitRecord(
            wait_id="wait-1",
            task_id=handle.task_id,
            kind="external_event",
            reason="wait for user",
            resume_token="resume-1",
        ))
        await runtime.preserve_for_restart()
        await runtime.close()

        restored = LocalTaskRuntime(
            state_path=state_path,
            wait_store=wait_store,
        )
        executor = RecordingExecutor()
        result = await restored.rebuild_schedulable_tasks({
            handle.task_id: executor,
        })
        assert result[0].action.value == "waiting"
        assert restored.inspect(handle.task_id).status.value == "waiting"
        assert executor.called is False

        wake = WakeEvent(
            event_id="wake-1",
            task_id=handle.task_id,
            source="external_message",
            wait_id=wait.wait_id,
            resume_token=wait.resume_token,
            event_type="user_input",
            payload={"content": "continue"},
        )
        assert await restored.resume_waiting_task(
            handle.task_id, wake) is True
        assert await restored.wait(handle.task_id) == "resumed"

    asyncio.run(scenario())


def test_hitl_metrics_export_latency_resources_and_failure_rates() -> None:
    base_case, _, _ = _approval_fixture()
    records = (
        WaitRecord(
            wait_id="wait-approved",
            task_id="task-1",
            kind="approval",
            status=WaitRecordStatus.RESOLVED,
            strategy=WaitExecutionStrategy.DEEP_SUSPEND,
            environment_snapshot_id="snapshot-1",
            created_at=10.0,
            resolved_at=70.0,
        ),
        WaitRecord(
            wait_id="wait-running",
            task_id="task-2",
            kind="external_event",
            status=WaitRecordStatus.PENDING,
            strategy=WaitExecutionStrategy.RUNNING,
            created_at=40.0,
        ),
    )
    case = ApprovalCase(
        case_id="approval-metric",
        request=base_case.request,
        status=ApprovalCaseStatus.APPROVED,
        created_at=20.0,
        resolved_at=50.0,
    )
    metrics = build_hitl_metrics(
        wait_records=records,
        approval_cases=(case,),
        failure_counts={"suspend": 1, "restore": 1},
        live_processes=2,
        live_environments=1,
        live_connections=3,
        live_background_tasks=4,
        workflow_total_seconds=200.0,
        now=100.0,
    )
    assert metrics.pending_waits == 1
    assert metrics.resolved_waits == 1
    assert metrics.wait_latency_p95_ms == 60_000.0
    assert metrics.approval_latency_p50_ms == 60_000.0
    assert metrics.environment_released_ratio == 0.5
    assert metrics.environment_retained_seconds == 60.0
    assert metrics.suspend_failure_rate == 0.5
    assert metrics.restore_failure_rate == 0.5
    assert metrics.workflow_wait_ratio == 0.6
    assert metrics.live_background_tasks == 4
