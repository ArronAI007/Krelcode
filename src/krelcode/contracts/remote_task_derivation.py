"""Derivations over ``remote_task`` contracts."""

from __future__ import annotations

from .loop import WaitCondition, WaitKind
from .remote_wire import RemoteTaskStatus
from krelcode.contracts.runtime_state import RuntimeTaskStatus
from .remote_task import RemoteRuntimeTaskProjection, RemoteTaskSnapshot

__all__ = [
    "project_remote_runtime_status",
]

def project_remote_runtime_status(
    snapshot: "RemoteTaskSnapshot",
) -> RemoteRuntimeTaskProjection:
    """Map remote Task state to a local projection without mutating Runtime."""
    status = RemoteTaskStatus(snapshot.status)
    remote_task_id = snapshot.binding.remote_task_id
    if status is RemoteTaskStatus.WAITING:
        return RemoteRuntimeTaskProjection(
            remote_status=status,
            runtime_status=RuntimeTaskStatus.WAITING,
            wait_condition=WaitCondition(
                kind=WaitKind.EXTERNAL_EVENT,
                request_id=remote_task_id,
                reason=snapshot.message or "remote agent waiting",
                resume_token=remote_task_id,
            ),
            reason=snapshot.message,
        )
    if status is RemoteTaskStatus.INPUT_REQUIRED:
        return RemoteRuntimeTaskProjection(
            remote_status=status,
            runtime_status=RuntimeTaskStatus.WAITING,
            wait_condition=WaitCondition(
                kind=WaitKind.USER_INPUT,
                request_id=remote_task_id,
                reason=snapshot.message or "remote agent input required",
                resume_token=remote_task_id,
            ),
            reason=snapshot.message,
        )
    if status is RemoteTaskStatus.PAUSED:
        return RemoteRuntimeTaskProjection(
            remote_status=status,
            runtime_status=RuntimeTaskStatus.PAUSED,
            reason=snapshot.message or "remote agent paused",
        )
    if status is RemoteTaskStatus.UNKNOWN:
        return RemoteRuntimeTaskProjection(
            remote_status=status,
            runtime_status=RuntimeTaskStatus.WAITING,
            wait_condition=WaitCondition(
                kind=WaitKind.EXTERNAL_EVENT,
                request_id=remote_task_id,
                reason=snapshot.message or "remote agent status unknown",
                resume_token=remote_task_id,
            ),
            reason=snapshot.message or "remote agent status unknown",
        )
    return RemoteRuntimeTaskProjection(
        remote_status=status,
        runtime_status={
            RemoteTaskStatus.SUBMITTED: RuntimeTaskStatus.QUEUED,
            RemoteTaskStatus.QUEUED: RuntimeTaskStatus.QUEUED,
            RemoteTaskStatus.RUNNING: RuntimeTaskStatus.RUNNING,
            RemoteTaskStatus.COMPLETED: RuntimeTaskStatus.COMPLETED,
            RemoteTaskStatus.FAILED: RuntimeTaskStatus.FAILED,
            RemoteTaskStatus.REJECTED: RuntimeTaskStatus.FAILED,
            RemoteTaskStatus.LOST: RuntimeTaskStatus.FAILED,
            RemoteTaskStatus.CANCELLED: RuntimeTaskStatus.CANCELLED,
        }[status],
        reason=snapshot.message,
    )
