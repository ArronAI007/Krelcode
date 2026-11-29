"""State projection helpers for AG-UI event mapping."""

from __future__ import annotations

from typing import Mapping

from ..core.events import (
    ApprovalRequested,
    ApprovalResolved,
    PlanUpdated,
    ProgressUpdated,
    RunCancelled,
    RunFailed,
    RunFinished,
    RunStarted,
    TaskStateChanged,
    UserInputRequested,
    UserInputResolved,
)
from ..core.session_events import SessionEvent


def state_for_event(
    event: SessionEvent,
    *,
    status: str = "",
) -> Mapping[str, object]:
    item = event.event
    state: dict[str, object] = {
        "sequence": event.sequence,
        "status": status or _status(item),
    }
    if isinstance(item, ProgressUpdated):
        state.update({
            "stage": item.stage,
            "milestone": item.milestone,
            "message": item.message,
            "completed": item.completed,
            "total": item.total,
            "percent": item.percent,
        })
    elif isinstance(item, PlanUpdated):
        state.update({
            "plan": {
                "items": list(item.items),
                "statuses": list(item.statuses),
                "activeIndex": item.active_index,
                "explanation": item.explanation,
            },
        })
    elif isinstance(item, TaskStateChanged):
        state.update({
            "status": item.state,
            "previousStatus": item.previous_state,
            "waitKind": item.wait_kind,
            "resumeToken": item.resume_token,
            "reason": item.reason,
        })
    elif isinstance(item, (ApprovalRequested, ApprovalResolved)):
        state.update({
            "requestId": item.request_id,
            "approval": True,
        })
    elif isinstance(item, (UserInputRequested, UserInputResolved)):
        state.update({
            "requestId": item.request_id,
            "userInput": True,
        })
    return state


def _status(item: object) -> str:
    if isinstance(item, RunStarted):
        return "running"
    if isinstance(item, RunFinished):
        return "completed"
    if isinstance(item, RunFailed):
        return "failed"
    if isinstance(item, RunCancelled):
        return "cancelled"
    if isinstance(item, ApprovalRequested):
        return "waiting_approval"
    if isinstance(item, UserInputRequested):
        return "waiting_input"
    return "running"


__all__ = ["state_for_event"]
