"""Five-layer error ownership, escalation and side-effect safety contracts."""

from __future__ import annotations

import pytest

from krelcode.contracts.recovery import (
    ErrorAction,
    ErrorEnvelope,
    ErrorLayer,
    FailureClass,
    RecoveryDecision,
    RecoveryStrategy,
    Repairability,
    SideEffectState,
    build_error_envelope,
    failure_owner,
)


@pytest.mark.parametrize(
    ("failure_class", "expected_layer", "expected_action"),
    [
        (FailureClass.TRANSIENT_PROVIDER, ErrorLayer.L2_STEP, ErrorAction.RETRY),
        (FailureClass.INVALID_ARGUMENTS, ErrorLayer.L1_TOOL, ErrorAction.REPAIR),
        (FailureClass.MISSING_ENVIRONMENT, ErrorLayer.L2_STEP, ErrorAction.REPAIR),
        (FailureClass.POLICY_DENIED, ErrorLayer.L1_TOOL, ErrorAction.FAIL_CLOSED),
        (FailureClass.PERMISSION_REQUIRED, ErrorLayer.L1_TOOL, ErrorAction.WAIT),
        (FailureClass.REPEATED_EXPLORATION, ErrorLayer.L3_LOOP, ErrorAction.REPLAN),
        (FailureClass.NO_PROGRESS, ErrorLayer.L3_LOOP, ErrorAction.ESCALATE),
        (FailureClass.SIDE_EFFECT_UNKNOWN, ErrorLayer.L1_TOOL, ErrorAction.HUMAN),
        (FailureClass.BUSINESS_GAP, ErrorLayer.L4_WORKFLOW, ErrorAction.ESCALATE),
        (FailureClass.STORAGE_UNAVAILABLE, ErrorLayer.L5_SYSTEM, ErrorAction.FAIL_CLOSED),
        (FailureClass.ACCEPTANCE_FAILED, ErrorLayer.L4_WORKFLOW, ErrorAction.REPAIR),
        (FailureClass.INTERNAL, ErrorLayer.L5_SYSTEM, ErrorAction.FAIL_CLOSED),
    ],
)
def test_failure_owner_matrix_is_explicit(
    failure_class: FailureClass,
    expected_layer: ErrorLayer,
    expected_action: ErrorAction,
) -> None:
    layer, action = failure_owner(failure_class)
    assert layer is expected_layer
    assert action is expected_action


def test_error_envelope_builds_owner_budget_and_correlation() -> None:
    envelope = build_error_envelope(
        FailureClass.TRANSIENT_PROVIDER,
        origin_layer=ErrorLayer.L1_TOOL,
        error_code="provider_timeout",
        attempt=2,
        retry_budget_remaining=1,
        deadline_at=123.0,
        cause_chain=("l1_tool:provider_timeout",),
        correlation={"task_id": "task-1", "turn_id": "turn-1"},
        evidence={"provider": "openai"},
        reason="transient timeout",
    )
    assert envelope.layer is ErrorLayer.L1_TOOL
    assert envelope.owner_layer is ErrorLayer.L2_STEP
    assert envelope.action is ErrorAction.RETRY
    assert envelope.retryable is True
    assert envelope.retry_budget_remaining == 1
    assert envelope.deadline_at == 123.0
    assert envelope.repairability is Repairability.AUTO_RETRY
    assert envelope.to_dict()["owner_layer"] == "l2_step"
    assert envelope.to_dict()["correlation"]["task_id"] == "task-1"


def test_unknown_and_committed_side_effects_never_auto_retry() -> None:
    unknown = build_error_envelope(
        FailureClass.SIDE_EFFECT_UNKNOWN,
        side_effect_state=SideEffectState.UNKNOWN,
        retryable=True,
    )
    assert unknown.action is ErrorAction.HUMAN
    assert unknown.retryable is False
    assert unknown.repairability is Repairability.USER_ACTION

    committed = build_error_envelope(
        FailureClass.TRANSIENT_PROVIDER,
        side_effect_state=SideEffectState.COMMITTED,
        action=ErrorAction.RETRY,
    )
    assert committed.action is ErrorAction.ESCALATE
    assert committed.retryable is False

    with pytest.raises(ValueError, match="side effect"):
        ErrorEnvelope(
            layer=ErrorLayer.L1_TOOL,
            owner_layer=ErrorLayer.L1_TOOL,
            failure_class=FailureClass.SIDE_EFFECT_UNKNOWN,
            action=ErrorAction.RETRY,
            side_effect_state=SideEffectState.UNKNOWN,
            retryable=True,
        )


def test_escalation_preserves_cause_chain_and_clears_retry() -> None:
    envelope = build_error_envelope(
        FailureClass.NO_PROGRESS,
        origin_layer=ErrorLayer.L3_LOOP,
        attempt=3,
        retry_budget_remaining=2,
        correlation={"task_id": "task-1"},
    )
    escalated = envelope.escalated(
        layer=ErrorLayer.L4_WORKFLOW,
        action=ErrorAction.HUMAN,
        reason="loop exhausted; workflow needs operator decision",
    )
    assert escalated.layer is ErrorLayer.L4_WORKFLOW
    assert escalated.owner_layer is ErrorLayer.L4_WORKFLOW
    assert escalated.action is ErrorAction.HUMAN
    assert escalated.retryable is False
    assert escalated.repairability is Repairability.REPLAN
    assert escalated.cause_chain == (
        "l3_loop:no_progress:no_progress",
    )
    assert escalated.correlation["task_id"] == "task-1"


def test_recovery_decision_projects_to_error_envelope() -> None:
    replan = RecoveryDecision(
        failure_class=FailureClass.REPEATED_EXPLORATION,
        strategy=RecoveryStrategy.REPLAN,
        repairability=Repairability.REPLAN,
        reason="same action failed repeatedly",
        retryable=True,
        requires_replan=True,
        attempt=2,
        evidence={"signature": "tool:write_file"},
    ).to_error_envelope()
    assert replan.layer is ErrorLayer.L3_LOOP
    assert replan.owner_layer is ErrorLayer.L3_LOOP
    assert replan.action is ErrorAction.REPLAN
    assert replan.retryable is True
    assert replan.attempt == 2
    assert replan.error_code == "recovery:replan"

    escalate = RecoveryDecision(
        failure_class=FailureClass.NO_PROGRESS,
        strategy=RecoveryStrategy.ESCALATE,
        repairability=Repairability.USER_ACTION,
        reason="loop exhausted",
        retryable=True,
        requires_user=True,
        attempt=3,
    ).to_error_envelope()
    assert escalate.action is ErrorAction.HUMAN
    assert escalate.retryable is False
    assert escalate.repairability is Repairability.USER_ACTION

    unknown = RecoveryDecision(
        failure_class=FailureClass.TRANSIENT_PROVIDER,
        strategy=RecoveryStrategy.BOUNDED_BACKOFF,
        repairability=Repairability.AUTO_RETRY,
        reason="unknown side effect",
        retryable=True,
    ).to_error_envelope(side_effect_state=SideEffectState.UNKNOWN)
    assert unknown.action is ErrorAction.HUMAN
    assert unknown.retryable is False
