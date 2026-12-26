"""Durable side-effect recovery matrix and external acceptance crash path."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest

from krelcode.decision.agent.turn.tool.side_effect_runtime import _external_object_fields
from krelcode.interfaces.channel.agui_recovery import build_recovery_snapshot
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.external_state import (
    ExternalObjectObservation,
    ExternalObjectRef,
    ExternalObjectState,
)
from krelcode.contracts.runtime_state import RuntimeTaskStatus
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.recovery_actions import (
    TaskRecoveryAction,
    decide_side_effect_recovery,
    project_task_recovery,
)
from krelcode.contracts.task_lifecycle import TaskContinuation
from krelcode.contracts.side_effects import (
    SideEffectCommitPhase,
    SideEffectIdempotencyCapability,
    SideEffectStatus,
    SideEffectSubmissionCertainty,
    TaskSideEffectRecord,
)
from krelcode.contracts.side_effects_derivation import evaluate_side_effect_replay
from krelcode.contracts.tool import (
    SideEffectKind,
    ToolSideEffectContract,
)
from krelcode.contracts.viewer import ViewerContext, ViewerRole
from krelcode.core.messages import ToolCall
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.external_state import LocalAuthoritativeQueryRegistry
from krelcode.scheduling.runtime.execution.task_state_store import state_to_mapping


def _mail_effect(
    *,
    status: SideEffectStatus,
    pre_checkpoint_id: str = "pre-mail-4",
) -> TaskSideEffectRecord:
    return TaskSideEffectRecord(
        effect_id="effect-mail-4",
        task_id="mail-task",
        kind="external_state",
        resource="customer-4",
        status=status,
        idempotency_key="action-mail-4",
        idempotency_capability=(
            SideEffectIdempotencyCapability.REQUEST_KEY),
        idempotency_scope="task:mail-task",
        capability_verified_at=1.0,
        submission_certainty=SideEffectSubmissionCertainty.UNKNOWN,
        pre_effect_checkpoint_id=pre_checkpoint_id,
        commit_phase=SideEffectCommitPhase.PRE_CHECKPOINT_SAVED,
        external_object_id="mail-4",
        external_object_type="email_message",
        external_system="mail-service",
        authoritative_query={"operation": "get_message"},
    )


def test_side_effect_recovery_matrix_fails_closed() -> None:
    committed = _mail_effect(status=SideEffectStatus.COMMITTED)
    not_applied = _mail_effect(status=SideEffectStatus.NOT_APPLIED)
    unknown = _mail_effect(status=SideEffectStatus.UNKNOWN)
    no_query = TaskSideEffectRecord(
        effect_id="effect-no-query",
        task_id="mail-task",
        kind="external_state",
        resource="customer-4",
        status=SideEffectStatus.PENDING,
    )

    committed_action = decide_side_effect_recovery(committed)
    retry_action = decide_side_effect_recovery(not_applied)
    verify_action = decide_side_effect_recovery(unknown)
    user_action = decide_side_effect_recovery(no_query)

    assert committed_action.action is TaskRecoveryAction.REUSE_COMPLETED
    assert retry_action.action is TaskRecoveryAction.START_UNEXECUTED
    assert retry_action.retry_safe
    assert verify_action.action is TaskRecoveryAction.VERIFY_EXTERNAL_STATE
    assert verify_action.queryable
    assert user_action.action is TaskRecoveryAction.REQUEST_USER
    assert user_action.requires_user
    assert no_query.status is SideEffectStatus.PENDING


@pytest.mark.parametrize(
    ("phase", "status", "certainty", "expected", "replay_allowed"),
    (
        (
            SideEffectCommitPhase.PREPARED,
            SideEffectStatus.PENDING,
            SideEffectSubmissionCertainty.NOT_SUBMITTED,
            TaskRecoveryAction.START_UNEXECUTED,
            False,
        ),
        (
            SideEffectCommitPhase.PRE_CHECKPOINT_SAVED,
            SideEffectStatus.PENDING,
            SideEffectSubmissionCertainty.NOT_SUBMITTED,
            TaskRecoveryAction.START_UNEXECUTED,
            False,
        ),
        (
            SideEffectCommitPhase.SUBMITTED,
            SideEffectStatus.PENDING,
            SideEffectSubmissionCertainty.UNKNOWN,
            TaskRecoveryAction.VERIFY_EXTERNAL_STATE,
            False,
        ),
        (
            SideEffectCommitPhase.RECEIPT_RECORDED,
            SideEffectStatus.COMMITTED,
            SideEffectSubmissionCertainty.CONFIRMED,
            TaskRecoveryAction.REUSE_COMPLETED,
            False,
        ),
        (
            SideEffectCommitPhase.POST_CHECKPOINT_SAVED,
            SideEffectStatus.COMMITTED,
            SideEffectSubmissionCertainty.CONFIRMED,
            TaskRecoveryAction.REUSE_COMPLETED,
            True,
        ),
        (
            SideEffectCommitPhase.STATE_COMMITTED,
            SideEffectStatus.COMMITTED,
            SideEffectSubmissionCertainty.CONFIRMED,
            TaskRecoveryAction.REUSE_COMPLETED,
            True,
        ),
        (
            SideEffectCommitPhase.RECONCILED,
            SideEffectStatus.COMMITTED,
            SideEffectSubmissionCertainty.CONFIRMED,
            TaskRecoveryAction.REUSE_COMPLETED,
            True,
        ),
    ),
)
def test_side_effect_commit_phase_recovery_matrix(
    phase: SideEffectCommitPhase,
    status: SideEffectStatus,
    certainty: SideEffectSubmissionCertainty,
    expected: TaskRecoveryAction,
    replay_allowed: bool,
) -> None:
    effect = _mail_effect(status=status)
    effect = TaskSideEffectRecord(
        effect_id=effect.effect_id,
        task_id=effect.task_id,
        kind=effect.kind,
        resource=effect.resource,
        status=status,
        idempotency_key=effect.idempotency_key,
        idempotency_capability=effect.idempotency_capability,
        idempotency_scope=effect.idempotency_scope,
        capability_verified_at=effect.capability_verified_at,
        submission_certainty=certainty,
        pre_effect_checkpoint_id=(
            "pre-checkpoint"
            if phase is not SideEffectCommitPhase.PREPARED else ""),
        post_effect_checkpoint_id=(
            "post-checkpoint"
            if phase.value in {
                "post_checkpoint_saved",
                "state_committed",
                "reconciled",
            } else ""
        ),
        commit_phase=phase,
        external_object_id=effect.external_object_id,
        external_object_type=effect.external_object_type,
        external_system=effect.external_system,
        authoritative_query=effect.authoritative_query,
        authoritative_result=(
            {"authoritative": True}
            if phase is SideEffectCommitPhase.RECONCILED else {}
        ),
        provider_receipt_id=(
            "receipt-4"
            if phase.value in {
                "receipt_recorded",
                "post_checkpoint_saved",
                "state_committed",
                "reconciled",
            } else ""
        ),
        provider_receipt_digest=(
            "digest-4"
            if phase.value in {
                "receipt_recorded",
                "post_checkpoint_saved",
                "state_committed",
                "reconciled",
            } else ""
        ),
    )

    decision = decide_side_effect_recovery(effect)
    replay = evaluate_side_effect_replay((effect,))

    assert decision.action is expected
    assert replay.allowed is replay_allowed


def test_external_contract_supplies_stable_operation_identity() -> None:
    contract = ToolSideEffectContract(
        kind=SideEffectKind.EXTERNAL_STATE,
        replay_safe=False,
        idempotent=True,
        idempotency_capability="request_key",
        authoritative_system="mail-service",
        authoritative_object_type="email_message",
        authoritative_query={"operation": "get_message"},
        operation_id_argument="operation_id",
        operation_id_result_field="message_id",
    )
    call = ToolCall(
        id="call-mail-4",
        name="send_mail",
        arguments={"operation_id": "mail-4"},
    )

    before = _external_object_fields(call, contract)
    after = _external_object_fields(
        call,
        contract,
        {"message_id": "provider-mail-4"},
    )

    assert before["object_id"] == "mail-4"
    assert before["system"] == "mail-service"
    assert before["object_type"] == "email_message"
    assert before["query"] == {"operation": "get_message"}
    assert after["object_id"] == "provider-mail-4"


def test_external_accepted_before_local_result_is_queried_not_replayed(
    tmp_path: Path,
) -> None:
    class BlockingExecutor(RuntimeTaskExecutorPort):
        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def execute(self, task: RuntimeTask) -> str:
            self.started.set()
            await asyncio.sleep(30)
            return "never"

    class RecoveryExecutor(RuntimeTaskExecutorPort):
        def __init__(self) -> None:
            self.calls = 0

        async def execute(self, task: RuntimeTask) -> str:
            self.calls += 1
            return "continued-after-verification"

    async def scenario() -> None:
        crash_dir = tmp_path / "crash"
        crash_dir.mkdir()
        state_path = tmp_path / "runtime" / "tasks.json"
        queries: list[str] = []
        registry = LocalAuthoritativeQueryRegistry()

        async def query_mail(
            ref: ExternalObjectRef,
        ) -> ExternalObjectObservation:
            queries.append(ref.object_id)
            return ExternalObjectObservation(
                ref=ref,
                state=ExternalObjectState.APPLIED,
                authoritative=True,
                digest="provider-result-digest",
                evidence={
                    "provider_receipt_id": "provider-mail-4",
                    "provider_receipt_digest": "receipt-digest",
                },
            )

        registry.register("mail-service", query_mail)
        runtime = LocalTaskRuntime(
            state_path=state_path,
            authoritative_query=registry,
        )
        first = BlockingExecutor()
        task = RuntimeTask(
            task_id="mail-task",
            turn_id="turn-mail",
            message="send five customer notices",
            application=ApplicationRequestFactory.from_input_source(
                "headless",
                goal="send five customer notices",
            ),
            origin_session_id="session-mail",
            continuation=TaskContinuation(
                objective="send five customer notices",
                recovery_checkpoint_id="context-mail",
            ),
        )
        handle = runtime.submit(task, first)
        await first.started.wait()
        runtime.record_side_effect(
            handle.task_id,
            _mail_effect(status=SideEffectStatus.PENDING),
        )
        checkpoint = runtime.request_checkpoint(
            handle.task_id,
            "side_effect_before",
            reason="record mail submission intent",
        )
        assert checkpoint is not None
        effect = runtime.inspect(handle.task_id).side_effects[0]
        runtime.update_side_effect(
            handle.task_id,
            effect.effect_id,
            effect.status,
            pre_effect_checkpoint_id=checkpoint.checkpoint_id,
            commit_phase=SideEffectCommitPhase.PRE_CHECKPOINT_SAVED,
        )

        crash_state = crash_dir / "tasks.json"
        crash_events = crash_dir / "tasks.json.events.jsonl"
        shutil.copy2(state_path, crash_state)
        shutil.copy2(
            state_path.with_name("tasks.json.events.jsonl"),
            crash_events,
        )
        await runtime.pause(handle.task_id)

        restored = LocalTaskRuntime(
            state_path=crash_state,
            authoritative_query=registry,
        )
        interrupted = restored.inspect(handle.task_id)
        assert interrupted.status is RuntimeTaskStatus.INTERRUPTED
        projection = project_task_recovery(
            task_id=handle.task_id,
            status=interrupted.status.value,
            side_effects=interrupted.side_effects,
            recovery_decision=interrupted.recovery_decision,
        )
        assert projection.action is TaskRecoveryAction.VERIFY_EXTERNAL_STATE
        snapshot = build_recovery_snapshot(
            task_id=handle.task_id,
            inspect=state_to_mapping(interrupted),
            events=(),
            viewer=ViewerContext(
                principal_id="local",
                tenant_id="local",
                roles=(ViewerRole.OBSERVER,),
            ),
        )
        assert (
            snapshot.state["recoveryAction"]["action"]
            == TaskRecoveryAction.VERIFY_EXTERNAL_STATE.value
        )

        recovery = RecoveryExecutor()
        recovered = await restored.recover(handle.task_id, recovery)
        assert await recovered.wait() == "continued-after-verification"
        assert queries == ["mail-4"]
        assert recovery.calls == 1
        final = restored.inspect(handle.task_id)
        assert final.status is RuntimeTaskStatus.COMPLETED
        assert final.side_effects[0].status is SideEffectStatus.COMMITTED
        assert final.side_effects[0].commit_phase is (
            SideEffectCommitPhase.RECONCILED
        )
        assert final.recovery_action.action is (
            TaskRecoveryAction.REUSE_COMPLETED
        )

    asyncio.run(scenario())
