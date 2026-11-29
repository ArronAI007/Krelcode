"""Role- and capability-aware event visibility decisions."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Mapping

from ..contracts.channel import ChannelBinding
from ..contracts.viewer import DetailLevel, ViewerContext, ViewerRole
from ..core.events import (
    AcceptanceEvaluated,
    ActionInterrupted,
    ApprovalRequested,
    ApprovalResolved,
    ArtifactLifecycleChanged,
    BudgetThresholdReached,
    BudgetUpdated,
    ContextAssembled,
    ContextCheckpointCreated,
    ContextCompressed,
    ContextDropped,
    ContextManifestCreated,
    ContextMicrocompacted,
    ErrorClassified,
    ErrorOccurred,
    HookTriggered,
    InterruptAcknowledged,
    InterruptRequested,
    LLMResponseReceived,
    LLMStreamDelta,
    LLMThinkingDelta,
    MiddlewareEvaluated,
    PermissionDenied,
    PlanUpdated,
    ProgressUpdated,
    RecoveryDecided,
    RunCancelled,
    RunFailed,
    RunFinished,
    RunStarted,
    SecurityDecisionRecorded,
    SideEffectConfirmationRequired,
    TaskStateChanged,
    ToolCallCompleted,
    ToolCallStarted,
    ToolOutputDelta,
    ToolProgress,
    UsageUpdated,
    UserInputRequested,
    UserInputResolved,
)
from ..core.session_events import SessionEvent
from ..session.semantic_protocol import classify_event


class EventDetail(str, Enum):
    NONE = "none"
    SUMMARY = "summary"
    FULL = "full"


@dataclass(frozen=True)
class ViewDecision:
    deliver: bool
    detail: EventDetail
    reason: str = ""


class EventViewPolicy:
    """One policy for customer, approver, operator and observer views."""

    _CRITICAL = (
        RunStarted,
        RunFinished,
        RunFailed,
        RunCancelled,
        TaskStateChanged,
        ProgressUpdated,
        PlanUpdated,
        ApprovalRequested,
        ApprovalResolved,
        UserInputRequested,
        UserInputResolved,
        ArtifactLifecycleChanged,
        ErrorClassified,
        ErrorOccurred,
        InterruptRequested,
        InterruptAcknowledged,
        ActionInterrupted,
        SideEffectConfirmationRequired,
        PermissionDenied,
    )
    _TOOL_DETAIL = (
        ToolCallStarted,
        ToolProgress,
        ToolOutputDelta,
        ToolCallCompleted,
    )
    _DEBUG = (
        LLMThinkingDelta,
        ContextAssembled,
        ContextManifestCreated,
        ContextDropped,
        ContextMicrocompacted,
        ContextCompressed,
        ContextCheckpointCreated,
        MiddlewareEvaluated,
        RecoveryDecided,
        HookTriggered,
    )

    def decide(
        self,
        event: SessionEvent,
        viewer: ViewerContext,
    ) -> ViewDecision:
        item = event.event
        visibility = classify_event(item).visibility.value
        if visibility in {"debug", "internal"}:
            return ViewDecision(
                deliver=viewer.can_debug,
                detail=EventDetail.FULL if viewer.can_debug else EventDetail.NONE,
                reason="debug_visibility",
            )
        if isinstance(item, self._CRITICAL):
            return self._critical_decision(item, viewer)
        if isinstance(item, self._TOOL_DETAIL):
            if viewer.is_operator:
                return ViewDecision(True, EventDetail.FULL, "operator_tool")
            if viewer.is_observer_only:
                return ViewDecision(False, EventDetail.NONE, "observer_tool")
            return ViewDecision(True, EventDetail.SUMMARY, "tool_summary")
        if isinstance(item, (
            LLMStreamDelta,
            LLMResponseReceived,
            AcceptanceEvaluated,
            BudgetUpdated,
            BudgetThresholdReached,
            UsageUpdated,
            SecurityDecisionRecorded,
        )):
            detail = (
                EventDetail.FULL
                if viewer.is_operator
                else EventDetail.SUMMARY
            )
            return ViewDecision(True, detail, "business_event")
        return ViewDecision(True, EventDetail.FULL, "default")

    def _critical_decision(
        self,
        item: object,
        viewer: ViewerContext,
    ) -> ViewDecision:
        if viewer.is_observer_only:
            if isinstance(item, (
                ProgressUpdated,
                PlanUpdated,
            )):
                return ViewDecision(
                    False, EventDetail.NONE, "observer_progress_hidden")
            if isinstance(item, (
                RunStarted,
                RunFinished,
                RunFailed,
                RunCancelled,
                TaskStateChanged,
                ApprovalRequested,
                ApprovalResolved,
                UserInputRequested,
                UserInputResolved,
                ArtifactLifecycleChanged,
                ErrorClassified,
                ErrorOccurred,
                InterruptRequested,
                InterruptAcknowledged,
                ActionInterrupted,
            )):
                return ViewDecision(
                    True, EventDetail.SUMMARY, "observer_state_only")
        if isinstance(item, (ApprovalRequested, UserInputRequested)):
            if viewer.is_approver or viewer.has_role(ViewerRole.OWNER):
                return ViewDecision(True, EventDetail.FULL, "actionable")
            return ViewDecision(True, EventDetail.SUMMARY, "approval_summary")
        if isinstance(item, (ArtifactLifecycleChanged, RunFinished)):
            return ViewDecision(True, EventDetail.FULL, "critical_result")
        if isinstance(item, (ErrorClassified, ErrorOccurred, RunFailed)):
            detail = (
                EventDetail.FULL
                if viewer.is_operator or viewer.detail_level is not DetailLevel.BUSINESS
                else EventDetail.SUMMARY
            )
            return ViewDecision(True, detail, "critical_error")
        return ViewDecision(True, EventDetail.FULL, "critical_state")


def viewer_from_binding(binding: ChannelBinding) -> ViewerContext:
    capability_meta = dict(binding.capabilities.metadata)
    binding_meta = dict(binding.metadata)
    raw_roles = (
        capability_meta.get("viewer_roles")
        or binding_meta.get("viewer_roles")
        or (ViewerRole.OWNER.value,)
    )
    raw_detail = (
        capability_meta.get("detail_level")
        or binding_meta.get("detail_level")
        or DetailLevel.BUSINESS.value
    )
    return ViewerContext(
        principal_id=binding.principal.principal_id,
        tenant_id=binding.principal.tenant_id,
        roles=_roles(raw_roles),
        detail_level=_detail(raw_detail),
        metadata={
            "channel_id": binding.thread.channel_id,
            **capability_meta,
        },
    )


def _roles(value: object) -> tuple[ViewerRole, ...]:
    values: object
    if isinstance(value, str):
        values = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = value
    else:
        values = (ViewerRole.OWNER.value,)
    roles: list[ViewerRole] = []
    for item in values:
        try:
            roles.append(ViewerRole(str(item)))
        except ValueError:
            continue
    return tuple(roles) or (ViewerRole.OWNER,)


def _detail(value: object) -> DetailLevel:
    try:
        return DetailLevel(str(value))
    except ValueError:
        return DetailLevel.BUSINESS


__all__ = [
    "EventDetail",
    "EventViewPolicy",
    "ViewDecision",
    "viewer_from_binding",
]
