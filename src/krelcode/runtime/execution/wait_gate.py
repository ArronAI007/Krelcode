"""Fail-closed gate that keeps pending HITL tasks out of dispatch."""

from __future__ import annotations

import time
from dataclasses import dataclass
from enum import Enum
from typing import Mapping

from ...contracts.approval_case import (
    ApprovalCase,
    ApprovalCaseStatus,
)
from ...contracts.approval_wake import ApprovalWakeDecision, ApprovalWakePayload
from krelcode.contracts.runtime_state import RuntimeTaskState
from ...contracts.task_lifecycle import TaskRecoveryCheck
from ...contracts.waiting import (
    WaitRecord,
    WaitRecordStatus,
    WakeEvent,
)


class PendingWaitGateAction(str, Enum):
    PROCEED = "proceed"
    HOLD = "hold"
    RESUME = "resume"
    REJECT = "reject"
    BLOCK = "block"


@dataclass(frozen=True)
class PendingWaitGateDecision:
    action: PendingWaitGateAction | str
    checks: tuple[TaskRecoveryCheck, ...] = ()
    waits: tuple[WaitRecord, ...] = ()
    selected_wait: WaitRecord | None = None
    approval_wake: ApprovalWakePayload | None = None
    reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "action", PendingWaitGateAction(self.action))
        object.__setattr__(self, "checks", tuple(self.checks))
        object.__setattr__(self, "waits", tuple(self.waits))
        object.__setattr__(self, "reason", str(self.reason or ""))


def evaluate_pending_wait_gate(
    *,
    state: RuntimeTaskState,
    wait_store: object | None,
    approval_case_store: object | None,
    wake_event: WakeEvent | None = None,
    allow_resume: bool = False,
    now: float | None = None,
) -> PendingWaitGateDecision:
    current = time.time() if now is None else float(now)
    find_pending = getattr(wait_store, "find_pending", None)
    if not callable(find_pending):
        if state.wait_kind or state.wait_reason or state.resume_token:
            check = TaskRecoveryCheck(
                code="wait.pending_store",
                passed=False,
                reason="wait store unavailable for a waiting task",
            )
            return PendingWaitGateDecision(
                PendingWaitGateAction.BLOCK,
                checks=(check,),
                reason=check.reason,
            )
        return PendingWaitGateDecision(PendingWaitGateAction.PROCEED)
    waits = tuple(
        item for item in find_pending(task_id=state.task_id)
        if WaitRecordStatus(item.status) is WaitRecordStatus.PENDING
    )
    if not waits:
        if state.wait_kind or state.wait_reason or state.resume_token:
            check = TaskRecoveryCheck(
                code="wait.pending_record",
                passed=False,
                reason="task state is waiting but no pending WaitRecord exists",
                evidence={
                    "wait_kind": state.wait_kind,
                    "resume_token": state.resume_token,
                },
            )
            return PendingWaitGateDecision(
                PendingWaitGateAction.BLOCK,
                checks=(check,),
                reason=check.reason,
            )
        return PendingWaitGateDecision(PendingWaitGateAction.PROCEED)
    pending_check = TaskRecoveryCheck(
        code="wait.pending_record",
        passed=True,
        evidence={
            "wait_ids": [item.wait_id for item in waits],
            "kinds": [item.kind for item in waits],
        },
    )
    approval_checks: list[TaskRecoveryCheck] = []
    approval_cases: dict[str, ApprovalCase] = {}
    for wait in waits:
        if wait.kind != "approval":
            continue
        if not wait.approval_case_id or approval_case_store is None:
            check = TaskRecoveryCheck(
                code="wait.approval_case",
                passed=False,
                reason="approval wait has no durable ApprovalCase store",
                evidence={"wait_id": wait.wait_id},
            )
            return PendingWaitGateDecision(
                PendingWaitGateAction.BLOCK,
                checks=(pending_check, check),
                waits=waits,
                selected_wait=wait,
                reason=check.reason,
            )
        get = getattr(approval_case_store, "get", None)
        case = get(wait.approval_case_id) if callable(get) else None
        if not isinstance(case, ApprovalCase):
            check = TaskRecoveryCheck(
                code="wait.approval_case",
                passed=False,
                reason="ApprovalCase is missing",
                evidence={"approval_case_id": wait.approval_case_id},
            )
            return PendingWaitGateDecision(
                PendingWaitGateAction.BLOCK,
                checks=(pending_check, check),
                waits=waits,
                selected_wait=wait,
                reason=check.reason,
            )
        if case.wait_id and case.wait_id != wait.wait_id:
            check = TaskRecoveryCheck(
                code="wait.approval_case",
                passed=False,
                reason="ApprovalCase is bound to a different wait",
            )
            return PendingWaitGateDecision(
                PendingWaitGateAction.BLOCK,
                checks=(pending_check, check),
                waits=waits,
                selected_wait=wait,
                reason=check.reason,
            )
        status = ApprovalCaseStatus(case.status)
        if status not in {
            ApprovalCaseStatus.PENDING,
            ApprovalCaseStatus.APPROVED,
        } or case.expired(now=current):
            check = TaskRecoveryCheck(
                code="wait.approval_case",
                passed=False,
                reason=f"ApprovalCase is not resumable: {status.value}",
            )
            return PendingWaitGateDecision(
                PendingWaitGateAction.BLOCK,
                checks=(pending_check, check),
                waits=waits,
                selected_wait=wait,
                reason=check.reason,
            )
        approval_cases[wait.wait_id] = case
        approval_checks.append(TaskRecoveryCheck(
            code="wait.approval_case",
            passed=True,
            evidence={
                "wait_id": wait.wait_id,
                "approval_case_id": case.case_id,
            },
        ))
    if wake_event is None or not allow_resume:
        return PendingWaitGateDecision(
            PendingWaitGateAction.HOLD,
            checks=(pending_check, *approval_checks),
            waits=waits,
            reason="task has pending Human-in-the-Loop or external wait",
        )
    selected = _matching_wait(waits, wake_event)
    if selected is None:
        check = TaskRecoveryCheck(
            code="wait.wake_binding",
            passed=False,
            reason="wake event does not match any pending wait",
        )
        return PendingWaitGateDecision(
            PendingWaitGateAction.BLOCK,
            checks=(pending_check, check),
            waits=waits,
            reason=check.reason,
        )
    binding_check = TaskRecoveryCheck(
        code="wait.wake_binding",
        passed=True,
        evidence={"wait_id": selected.wait_id},
    )
    if selected.kind != "approval":
        return PendingWaitGateDecision(
            PendingWaitGateAction.RESUME,
            checks=(pending_check, binding_check),
            waits=waits,
            selected_wait=selected,
            reason="matching external wake received",
        )
    case = approval_cases.get(selected.wait_id)
    if case is None:
        check = TaskRecoveryCheck(
            code="wait.approval_case",
            passed=False,
            reason="selected approval wait has no validated ApprovalCase",
        )
        return PendingWaitGateDecision(
            PendingWaitGateAction.BLOCK,
            checks=(pending_check, binding_check, check),
            waits=waits,
            selected_wait=selected,
            reason=check.reason,
        )
    payload_raw = dict(wake_event.payload)
    try:
        payload = ApprovalWakePayload.from_mapping(payload_raw)
    except (TypeError, ValueError) as exc:
        check = TaskRecoveryCheck(
            code="wait.approval_payload",
            passed=False,
            reason=f"typed approval wake required: {exc}",
        )
        return PendingWaitGateDecision(
            PendingWaitGateAction.BLOCK,
            checks=(pending_check, binding_check, check),
            waits=waits,
            selected_wait=selected,
            reason=check.reason,
        )
    errors = list(payload.validate(
        case=case,
        wait=selected,
        now=current,
    ))
    if payload.event_id != wake_event.event_id:
        errors.append("approval wake event id 不匹配")
    check = TaskRecoveryCheck(
        code="wait.approval_payload",
        passed=not errors,
        reason="; ".join(errors),
        evidence=payload.to_mapping(),
    )
    if errors:
        return PendingWaitGateDecision(
            PendingWaitGateAction.BLOCK,
            checks=(pending_check, binding_check, check),
            waits=waits,
            selected_wait=selected,
            approval_wake=payload,
            reason=check.reason,
        )
    if payload.decision is not ApprovalWakeDecision.APPROVE:
        return PendingWaitGateDecision(
            PendingWaitGateAction.REJECT,
            checks=(pending_check, binding_check, check),
            waits=waits,
            selected_wait=selected,
            approval_wake=payload,
            reason=(
                "approval decision: "
                f"{ApprovalWakeDecision(payload.decision).value}"),
        )
    return PendingWaitGateDecision(
        PendingWaitGateAction.RESUME,
        checks=(pending_check, binding_check, check),
        waits=waits,
        selected_wait=selected,
        approval_wake=payload,
        reason="verified approval wake received",
    )


def _matching_wait(
    waits: tuple[WaitRecord, ...],
    event: WakeEvent,
) -> WaitRecord | None:
    for record in waits:
        if event.wait_id and event.wait_id == record.wait_id:
            return record
        if (
            event.resume_token
            and event.resume_token == record.resume_token
        ):
            return record
    return None


__all__ = [
    "PendingWaitGateAction",
    "PendingWaitGateDecision",
    "evaluate_pending_wait_gate",
]
