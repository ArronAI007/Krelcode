"""Task snapshot construction for AG-UI slow-consumer recovery."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

from krelcode.contracts.semantic_events import SemanticCategory
from krelcode.contracts.viewer import ViewerContext
from krelcode.core.events import ApprovalRequested, ApprovalResolved, ArtifactLifecycleChanged, RunCancelled, RunFailed, RunFinished, UserInputRequested, UserInputResolved
from krelcode.core.session_events import SessionEvent
from krelcode.state.session.semantic_protocol import classify_event


@dataclass(frozen=True)
class AGUIRecoverySnapshot:
    task_id: str
    cursor: int
    state: Mapping[str, object]
    pending_events: tuple[SessionEvent, ...]
    artifacts: tuple[Mapping[str, object], ...]
    recent_critical: tuple[Mapping[str, object], ...]

    def summary(self) -> Mapping[str, object]:
        return {
            "taskId": self.task_id,
            "cursor": self.cursor,
            "snapshot": dict(self.state),
            "artifacts": [dict(item) for item in self.artifacts],
            "recentCritical": [
                dict(item) for item in self.recent_critical
            ],
        }


def build_recovery_snapshot(
    *,
    task_id: str,
    inspect: Mapping[str, object],
    events: Sequence[SessionEvent],
    viewer: ViewerContext,
) -> AGUIRecoverySnapshot:
    approvals: dict[str, SessionEvent] = {}
    inputs: dict[str, SessionEvent] = {}
    artifacts: dict[str, Mapping[str, object]] = {}
    recent: list[Mapping[str, object]] = []
    cursor = _cursor(inspect)
    for event in events:
        cursor = max(cursor, event.sequence)
        item = event.event
        if isinstance(item, ApprovalRequested):
            approvals[item.request_id or item.tool_call.id] = event
        elif isinstance(item, ApprovalResolved):
            approvals.pop(item.request_id, None)
        elif isinstance(item, UserInputRequested):
            inputs[item.request_id] = event
        elif isinstance(item, UserInputResolved):
            inputs.pop(item.request_id, None)
        elif isinstance(item, ArtifactLifecycleChanged):
            artifacts[item.artifact_id] = {
                "artifactId": item.artifact_id,
                "status": item.status,
                "summary": item.summary,
                "uri": item.uri,
                "version": item.version,
                "digest": item.digest,
            }
        classification = classify_event(item)
        if classification.category in {
            SemanticCategory.STATE,
            SemanticCategory.APPROVAL,
            SemanticCategory.ARTIFACT,
            SemanticCategory.ERROR,
        }:
            recent.append({
                "sequence": event.sequence,
                "type": event.event_type,
                "category": classification.category.value,
            })
    state = _viewer_state(inspect, viewer)
    return AGUIRecoverySnapshot(
        task_id=task_id,
        cursor=cursor,
        state=state,
        pending_events=tuple([*approvals.values(), *inputs.values()]),
        artifacts=tuple(artifacts.values()),
        recent_critical=tuple(recent[-20:]),
    )


def _viewer_state(
    inspect: Mapping[str, object],
    viewer: ViewerContext,
) -> Mapping[str, object]:
    state: dict[str, object] = {
        "taskId": str(inspect.get("task_id") or ""),
        "status": str(inspect.get("status") or ""),
        "waitKind": str(inspect.get("wait_kind") or ""),
        "waitReason": str(inspect.get("wait_reason") or ""),
        "resumeToken": str(inspect.get("resume_token") or ""),
        "recoveryAction": inspect.get("recovery_action"),
    }
    if viewer.is_operator:
        state.update({
            "turnId": inspect.get("turn_id"),
            "parentTaskId": inspect.get("parent_task_id"),
            "continuation": inspect.get("continuation"),
            "sideEffects": inspect.get("side_effects"),
            "recoveryDecision": inspect.get("recovery_decision"),
        })
    result = inspect.get("result")
    if isinstance(result, Mapping):
        state["result"] = {
            key: result.get(key)
            for key in ("status", "summary", "artifact_id", "uri")
            if key in result
        }
    error = inspect.get("error_info")
    if isinstance(error, Mapping):
        state["error"] = (
            error
            if viewer.is_operator
            else {"category": error.get("category"), "message": "任务执行失败"}
        )
    return state


def _cursor(inspect: Mapping[str, object]) -> int:
    raw = inspect.get("event_cursor")
    if isinstance(raw, Mapping):
        try:
            return max(0, int(str(raw.get("sequence") or 0)))
        except ValueError:
            return 0
    return 0


__all__ = ["AGUIRecoverySnapshot", "build_recovery_snapshot"]
