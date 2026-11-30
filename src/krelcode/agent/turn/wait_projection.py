"""Project loop wait transitions into durable WaitRecords."""

from __future__ import annotations

from typing import Mapping, Optional

from ...contracts.task_lifecycle import TaskContinuation
from ...contracts.waiting import WaitRecord, WaitRecordStorePort, WaitTimeoutAction


def record_wait_record(
    store: Optional[WaitRecordStorePort],
    *,
    task_id: str,
    session_id: str,
    wait: Mapping[str, object],
    continuation: Optional[TaskContinuation],
) -> WaitRecord | None:
    if store is None:
        return None
    raw_events = wait.get("accepted_event_types")
    workspace = (
        continuation.workspace_continuation
        if continuation is not None else None
    )
    try:
        return store.create(WaitRecord(
            wait_id="",
            task_id=task_id,
            session_id=session_id,
            kind=str(wait.get("kind") or "external_event"),
            reason=str(wait.get("reason") or ""),
            resume_token=str(
                wait.get("resume_token") or wait.get("request_id") or ""),
            accepted_event_types=(
                tuple(str(item) for item in raw_events)
                if isinstance(raw_events, (list, tuple)) else ()
            ),
            deadline_at=(
                float(str(wait["deadline_at"]))
                if wait.get("deadline_at") is not None else None
            ),
            timeout_action=WaitTimeoutAction(
                str(wait.get("timeout_action") or "escalate")),
            continuation_id=str(
                continuation.recovery_checkpoint_id
                if continuation is not None else ""),
            workspace_snapshot_id=str(
                getattr(workspace, "snapshot_id", "") or ""),
            environment_snapshot_id=str(
                getattr(workspace, "snapshot_id", "") or ""),
        ))
    except (TypeError, ValueError):
        return None


def resolve_wait_record(
    store: Optional[WaitRecordStorePort],
    task_id: str,
) -> None:
    if store is None:
        return
    for record in store.find_pending(task_id=task_id):
        store.resolve(record.wait_id)


__all__ = ["record_wait_record", "resolve_wait_record"]
