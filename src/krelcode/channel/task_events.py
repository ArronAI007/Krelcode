"""Decode durable Daemon task-journal records into SessionEvents."""

from __future__ import annotations

from typing import Mapping, Optional

from ..core.events import (
    AcceptanceEvaluated,
    ActionInterrupted,
    ActionStateChanged,
    AgentEvent,
    ApprovalRequested,
    ApprovalResolved,
    ArtifactLifecycleChanged,
    BudgetThresholdReached,
    BudgetUpdated,
    DirectiveApplied,
    ErrorClassified,
    ErrorOccurred,
    InterruptAcknowledged,
    InterruptRequested,
    LoopPhaseChanged,
    PlanUpdated,
    ProgressUpdated,
    QueryPhaseChanged,
    RunCancelled,
    RunFailed,
    RunFinished,
    RunStarted,
    SideEffectConfirmationRequired,
    StepStarted,
    TaskStateChanged,
    ToolCallCompleted,
    ToolCallStarted,
    ToolProgress,
    UsageUpdated,
    UserInputRequested,
    UserInputResolved,
    UserSteered,
)
from ..core.messages import ToolCall
from ..core.session_events import SessionEvent, as_session_event_payload


def decode_task_event(record: Mapping[str, object]) -> Optional[SessionEvent]:
    payload_raw = record.get("payload")
    payload = payload_raw if isinstance(payload_raw, Mapping) else {}
    event_raw = payload.get("session_event")
    event_payload = event_raw if isinstance(event_raw, Mapping) else {}
    event_type = str(record.get("event_type") or "")
    event = _decode_event(event_type, event_payload)
    if event is None:
        return None
    try:
        narrowed = as_session_event_payload(event)
    except TypeError:
        return None
    return SessionEvent(
        turn_id=str(
            event_payload.get("turn_id")
            or payload.get("turn_id")
            or ""),
        sequence=_int(record.get("sequence")),
        event=narrowed,
        session_id=str(payload.get("session_id") or ""),
        timestamp=_float(record.get("timestamp")),
        task_id=str(record.get("task_id") or ""),
        parent_task_id=str(record.get("parent_task_id") or ""),
        call_id=str(payload.get("call_id") or ""),
    )


def _decode_event(
    event_type: str,
    data: Mapping[str, object],
) -> Optional[AgentEvent]:
    if event_type == "RunStarted":
        return RunStarted(
            user_input=str(data.get("user_input") or ""),
            turn_id=str(data.get("turn_id") or ""),
            session_id=str(data.get("session_id") or ""),
            task_id=str(data.get("task_id") or ""),
            parent_task_id=str(data.get("parent_task_id") or ""),
            call_id=str(data.get("call_id") or ""),
            application=_mapping(data.get("application")),
            agent_contract=_mapping(data.get("agent_contract")),
        )
    if event_type == "StepStarted":
        return StepStarted(_int(data.get("step")))
    if event_type == "QueryPhaseChanged":
        return QueryPhaseChanged(
            str(data.get("phase") or ""),
            str(data.get("detail") or ""),
        )
    if event_type == "LoopPhaseChanged":
        return LoopPhaseChanged(
            phase=str(data.get("phase") or ""),
            previous_phase=str(data.get("previous_phase") or ""),
            reason=str(data.get("reason") or ""),
            step=_int(data.get("step")),
            transition=_mapping(data.get("transition")),
        )
    if event_type == "BudgetUpdated":
        return BudgetUpdated(_mapping(data.get("budget")))
    if event_type == "BudgetThresholdReached":
        return BudgetThresholdReached(
            level=str(data.get("level") or ""),
            dimensions=_strings(data.get("dimensions")),
            budget=_mapping(data.get("budget")),
        )
    if event_type == "UsageUpdated":
        return UsageUpdated(_mapping(data.get("usage")))
    if event_type == "TaskStateChanged":
        return TaskStateChanged(
            task_id=str(data.get("task_id") or ""),
            state=str(data.get("state") or ""),
            previous_state=str(data.get("previous_state") or ""),
            reason=str(data.get("reason") or ""),
            wait_kind=str(data.get("wait_kind") or ""),
            resume_token=str(data.get("resume_token") or ""),
            checkpoint_id=str(data.get("checkpoint_id") or ""),
            turn_id=str(data.get("turn_id") or ""),
            metadata=_mapping(data.get("metadata")),
        )
    if event_type == "ProgressUpdated":
        return ProgressUpdated(
            stage=str(data.get("stage") or ""),
            milestone=str(data.get("milestone") or ""),
            message=str(data.get("message") or ""),
            completed=_optional_int(data.get("completed")),
            total=_optional_int(data.get("total")),
            percent=_optional_float(data.get("percent")),
            step=_int(data.get("step")),
            metadata=_mapping(data.get("metadata")),
        )
    if event_type == "PlanUpdated":
        return PlanUpdated(
            items=_strings(data.get("items")),
            active_index=_int(data.get("active_index")),
            statuses=_strings(data.get("statuses")),
            explanation=str(data.get("explanation") or ""),
            turn_id=str(data.get("turn_id") or ""),
            plan_control=_mapping(data.get("plan_control")),
        )
    if event_type == "ToolCallStarted":
        return ToolCallStarted(_tool_call(data.get("tool_call")))
    if event_type == "ToolProgress":
        return ToolProgress(
            tool_call_id=str(data.get("tool_call_id") or ""),
            tool_name=str(data.get("tool_name") or ""),
            message=str(data.get("message") or ""),
            data=dict(_mapping(data.get("data"))),
        )
    if event_type == "ToolCallCompleted":
        return ToolCallCompleted(
            tool_call=_tool_call(data.get("tool_call")),
            content=str(data.get("content") or ""),
            is_error=bool(data.get("is_error", False)),
            data=dict(_mapping(data.get("data"))),
            diagnostics=dict(_mapping(data.get("diagnostics"))),
        )
    if event_type == "ActionStateChanged":
        return ActionStateChanged(
            action_id=str(data.get("action_id") or ""),
            status=str(data.get("status") or ""),
            capability_id=str(data.get("capability_id") or ""),
            detail=_mapping(data.get("detail")),
        )
    if event_type == "ApprovalRequested":
        return ApprovalRequested(
            tool_call=_tool_call(data.get("tool_call")),
            reason=str(data.get("reason") or ""),
            request_id=str(data.get("request_id") or ""),
            approval_request=_mapping(data.get("approval_request")),
        )
    if event_type == "ApprovalResolved":
        return ApprovalResolved(
            request_id=str(data.get("request_id") or ""),
            decision=str(data.get("decision") or ""),
            tool_call_id=str(data.get("tool_call_id") or ""),
            tool_name=str(data.get("tool_name") or ""),
            scope=str(data.get("scope") or "action"),
            approver=str(data.get("approver") or ""),
            reason=str(data.get("reason") or ""),
            grant_id=str(data.get("grant_id") or ""),
            expires_at=_float(data.get("expires_at")),
            revalidation=str(data.get("revalidation") or ""),
            metadata=_mapping(data.get("metadata")),
        )
    if event_type == "ArtifactLifecycleChanged":
        return ArtifactLifecycleChanged(
            artifact_id=str(data.get("artifact_id") or ""),
            status=str(data.get("status") or ""),
            kind=str(data.get("kind") or "artifact"),
            uri=str(data.get("uri") or ""),
            media_type=str(data.get("media_type") or ""),
            version=str(data.get("version") or ""),
            digest=str(data.get("digest") or ""),
            size=_int(data.get("size")),
            task_id=str(data.get("task_id") or ""),
            action_id=str(data.get("action_id") or ""),
            summary=str(data.get("summary") or ""),
            metadata=_mapping(data.get("metadata")),
        )
    if event_type == "ErrorClassified":
        return ErrorClassified(
            category=str(data.get("category") or "internal"),
            code=str(data.get("code") or "unknown"),
            message=str(data.get("message") or ""),
            source=str(data.get("source") or ""),
            retryable=bool(data.get("retryable", False)),
            retry_after=_float(data.get("retry_after")),
            side_effect_status=str(data.get("side_effect_status") or ""),
            requires_user=bool(data.get("requires_user", False)),
            recovery_options=_strings(data.get("recovery_options")),
            details=_mapping(data.get("details")),
        )
    if event_type == "ErrorOccurred":
        return ErrorOccurred(
            str(data.get("error") or ""),
            str(data.get("context") or ""),
        )
    if event_type == "RunFinished":
        return RunFinished(
            str(data.get("final_text") or ""),
            str(data.get("turn_id") or ""),
        )
    if event_type == "RunCancelled":
        return RunCancelled(
            str(data.get("reason") or "用户中止"),
            str(data.get("turn_id") or ""),
        )
    if event_type == "RunFailed":
        return RunFailed(
            reason=str(data.get("reason") or ""),
            termination=str(data.get("termination") or "failed"),
            turn_id=str(data.get("turn_id") or ""),
            detail=str(data.get("detail") or ""),
            unfinished=_mapping(data.get("unfinished")),
        )
    if event_type == "UserSteered":
        return UserSteered(str(data.get("text") or ""))
    if event_type == "DirectiveApplied":
        return DirectiveApplied(
            directive_id=str(data.get("directive_id") or ""),
            kind=str(data.get("kind") or "add_requirement"),
            status=str(data.get("status") or "applied"),
            plan_revision_id=str(data.get("plan_revision_id") or ""),
            requires_reapproval=bool(
                data.get("requires_reapproval", False)),
            evidence=_mapping(data.get("evidence")),
        )
    if event_type == "UserInputRequested":
        return UserInputRequested(
            request_id=str(data.get("request_id") or ""),
            prompt=str(data.get("prompt") or ""),
            options=_strings(data.get("options")),
            allow_free_text=bool(data.get("allow_free_text", True)),
        )
    if event_type == "UserInputResolved":
        return UserInputResolved(
            request_id=str(data.get("request_id") or ""),
            answered=bool(data.get("answered", False)),
        )
    if event_type == "AcceptanceEvaluated":
        return AcceptanceEvaluated(_mapping(data.get("acceptance")))
    if event_type == "SideEffectConfirmationRequired":
        return SideEffectConfirmationRequired(
            effect_id=str(data.get("effect_id") or ""),
            task_id=str(data.get("task_id") or ""),
            action_id=str(data.get("action_id") or ""),
            tool_call_id=str(data.get("tool_call_id") or ""),
            kind=str(data.get("kind") or ""),
            resource=str(data.get("resource") or ""),
            status=str(data.get("status") or "unknown"),
            reason=str(data.get("reason") or ""),
            evidence=_mapping(data.get("evidence")),
        )
    if event_type == "InterruptRequested":
        return InterruptRequested(
            request_id=str(data.get("request_id") or ""),
            scope=str(data.get("scope") or "action"),
            task_id=str(data.get("task_id") or ""),
            action_id=str(data.get("action_id") or ""),
            reason=str(data.get("reason") or ""),
            operator=str(data.get("operator") or ""),
            force=bool(data.get("force", False)),
        )
    if event_type == "InterruptAcknowledged":
        return InterruptAcknowledged(
            request_id=str(data.get("request_id") or ""),
            scope=str(data.get("scope") or "action"),
            task_id=str(data.get("task_id") or ""),
            action_id=str(data.get("action_id") or ""),
            task_preserved=bool(data.get("task_preserved", True)),
        )
    if event_type == "ActionInterrupted":
        return ActionInterrupted(
            action_id=str(data.get("action_id") or ""),
            tool_call_id=str(data.get("tool_call_id") or ""),
            reason=str(data.get("reason") or ""),
            request_id=str(data.get("request_id") or ""),
            task_preserved=bool(data.get("task_preserved", True)),
        )
    return None


def _tool_call(value: object) -> ToolCall:
    data = value if isinstance(value, Mapping) else {}
    return ToolCall(
        id=str(data.get("id") or ""),
        name=str(data.get("name") or ""),
        arguments=dict(_mapping(data.get("arguments"))),
    )


def _mapping(value: object) -> Mapping[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _strings(value: object) -> tuple[str, ...]:
    values: object
    if isinstance(value, str):
        values = (value,)
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        values = ()
    return tuple(str(item) for item in values)


def _int(value: object) -> int:
    try:
        return int(str(value)) if value not in (None, "") else 0
    except (TypeError, ValueError):
        return 0


def _optional_int(value: object) -> Optional[int]:
    return None if value in (None, "") else _int(value)


def _float(value: object) -> float:
    try:
        return float(str(value)) if value not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


def _optional_float(value: object) -> Optional[float]:
    return None if value in (None, "") else _float(value)


__all__ = ["decode_task_event"]
