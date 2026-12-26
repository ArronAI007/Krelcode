"""Status and compensation helpers for workflow runs."""

from __future__ import annotations

from krelcode.contracts.runtime_state import RuntimeTaskStatus
from krelcode.contracts.runtime_state import RuntimeTaskState
from krelcode.contracts.side_effects import SideEffectStatus
from krelcode.contracts.workflow_execution import WorkflowNodeExecutionStatus


def _workflow_status(
    status: RuntimeTaskStatus,
) -> WorkflowNodeExecutionStatus:
    if status in {
        RuntimeTaskStatus.WAITING,
        RuntimeTaskStatus.WAITING_STORAGE,
    }:
        return WorkflowNodeExecutionStatus.WAITING
    if status is RuntimeTaskStatus.COMPLETED:
        return WorkflowNodeExecutionStatus.COMPLETED
    if status is RuntimeTaskStatus.CANCELLED:
        return WorkflowNodeExecutionStatus.CANCELLED
    if status in {
        RuntimeTaskStatus.FAILED,
        RuntimeTaskStatus.TIMED_OUT,
    }:
        return WorkflowNodeExecutionStatus.FAILED
    if status is RuntimeTaskStatus.INTERRUPTED:
        return WorkflowNodeExecutionStatus.BLOCKED
    if status is RuntimeTaskStatus.PAUSED:
        return WorkflowNodeExecutionStatus.BLOCKED
    return WorkflowNodeExecutionStatus.RUNNING


def _compensation_required(state: RuntimeTaskState) -> bool:
    return any(
        SideEffectStatus(item.status) not in {
            SideEffectStatus.NOT_APPLIED,
            SideEffectStatus.COMPENSATED,
        }
        for item in state.side_effects
    )
