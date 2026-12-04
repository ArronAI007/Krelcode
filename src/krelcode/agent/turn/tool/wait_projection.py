"""Project loop wait transitions into durable WaitRecords."""

from __future__ import annotations

import time
from typing import Mapping, Optional

from krelcode.contracts.task_lifecycle import TaskContinuation
from ....contracts.waiting import (
    WaitExecutionDecision,
    WaitRecord,
    WaitRecordStorePort,
    WaitSuspendResult,
    WaitTimeoutAction,
)


def record_wait_record(
    store: Optional[WaitRecordStorePort],
    *,
    task_id: str,
    session_id: str,
    wait: Mapping[str, object],
    continuation: Optional[TaskContinuation],
    decision: Optional[WaitExecutionDecision] = None,
    suspend_result: Optional[WaitSuspendResult] = None,
) -> WaitRecord | None:
    if store is None:
        return None
    now = time.time()
    raw_events = wait.get("accepted_event_types")
    raw_metadata = wait.get("metadata")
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
                if wait.get("deadline_at") is not None
                else (
                    now + decision.expected_wait_seconds
                    if decision is not None
                    and decision.expected_wait_seconds > 0
                    else None
                )
            ),
            timeout_action=WaitTimeoutAction(
                str(
                    wait.get("timeout_action")
                    or (
                        raw_metadata.get("timeout_action")
                        if isinstance(raw_metadata, Mapping) else ""
                    )
                    or (
                        "fail"
                        if str(wait.get("kind") or "") == "approval"
                        else "escalate"
                    )
                )),
            continuation_id=str(
                continuation.recovery_checkpoint_id
                if continuation is not None else ""),
            approval_case_id=str(
                raw_metadata.get("approval_case_id")
                if isinstance(raw_metadata, Mapping) else ""),
            workspace_snapshot_id=str(
                getattr(workspace, "snapshot_id", "") or ""),
            environment_snapshot_id=str(
                (
                    suspend_result.snapshot_id
                    if suspend_result is not None
                    and suspend_result.snapshot_id
                    else getattr(workspace, "snapshot_id", "") or ""
                )),
            environment_snapshot_digest=str(
                (
                    suspend_result.snapshot_digest
                    if suspend_result is not None
                    and suspend_result.snapshot_digest
                    else getattr(
                        workspace, "snapshot_workspace_digest", "") or ""
                )),
            strategy=(
                suspend_result.decision.strategy
                if suspend_result is not None
                else decision.strategy
                if decision is not None else "running"
            ),
            expected_wait_seconds=(
                decision.expected_wait_seconds
                if decision is not None else 0.0),
            keep_cost=decision.keep_cost if decision is not None else 0.0,
            suspend_cost=(
                decision.suspend_cost if decision is not None else 0.0),
            suspend_reason=(
                decision.reason if decision is not None else ""),
            environment_evidence=(
                dict(suspend_result.evidence)
                if suspend_result is not None else {}),
            metadata={
                **(
                    dict(raw_metadata)
                    if isinstance(raw_metadata, Mapping) else {}
                ),
                "blocking_resources": list(
                    decision.blocking_resources
                    if decision is not None else ()),
                "unconfirmed_side_effects": list(
                    decision.unconfirmed_side_effects
                    if decision is not None else ()),
            },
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
