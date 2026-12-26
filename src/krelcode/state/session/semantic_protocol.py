"""Stable semantic classification for external task event streams."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from krelcode.contracts.semantic_events import EventVisibility, SemanticCategory
from krelcode.core.events import AcceptanceEvaluated, ActionInterrupted, ActionStateChanged, ApprovalRequested, ApprovalResolved, ArtifactLifecycleChanged, BudgetThresholdReached, BudgetUpdated, DirectiveApplied, EnvironmentLifecycleChanged, ErrorClassified, ErrorOccurred, HookTriggered, InterruptAcknowledged, InterruptRequested, LLMAttemptCompleted, LLMResponseReceived, LLMStreamDelta, LLMThinkingDelta, LoopPhaseChanged, MiddlewareEvaluated, ObservationRecorded, PermissionDenied, PlanUpdated, ProgressUpdated, QueryPhaseChanged, RecoveryDecided, RunCancelled, RunFailed, RunFinished, RunStarted, SecurityDecisionRecorded, ShellJobFinished, ShellJobOutput, ShellJobStarted, SideEffectConfirmationRequired, StepStarted, SubagentFeedUpdated, SubagentFinished, SubagentSpawned, SubagentStateChanged, TaskStateChanged, ToolCallCompleted, ToolCallStarted, ToolOutputDelta, ToolProgress, UsageUpdated, UserInputRequested, UserInputResolved, UserSteered
from krelcode.core.events import SandboxDegraded, AgentEvent
from krelcode.core.context_events import CompactCheckpointCreated, CompactionRehydrated, CompactionValidated, ContextAssembled, ContextCheckpointCreated, ContextCompressed, ContextDropped, ContextManifestCreated, ContextMicrocompacted, ContextWarning, KnowledgeLoaded, MemoryCandidateObserved, MemoryLoaded, MemoryWritten


@dataclass(frozen=True)
class SemanticClassification:
    category: SemanticCategory
    visibility: EventVisibility


def classify_event(event: AgentEvent) -> SemanticClassification:
    if isinstance(event, (
        LLMStreamDelta,
        LLMResponseReceived,
        RunFinished,
    )):
        return SemanticClassification(
            SemanticCategory.TEXT, EventVisibility.USER)
    if isinstance(event, (
        ProgressUpdated,
        StepStarted,
        QueryPhaseChanged,
        LoopPhaseChanged,
        PlanUpdated,
        UserSteered,
        DirectiveApplied,
        InterruptRequested,
        InterruptAcknowledged,
        ActionInterrupted,
    )):
        return SemanticClassification(
            SemanticCategory.PROGRESS, EventVisibility.USER)
    if isinstance(event, (
        ToolCallStarted,
        ToolProgress,
        ToolOutputDelta,
        ToolCallCompleted,
        ActionStateChanged,
        ShellJobStarted,
        ShellJobOutput,
        ShellJobFinished,
        SubagentSpawned,
        SubagentFeedUpdated,
        SubagentStateChanged,
        SubagentFinished,
    )):
        return SemanticClassification(
            SemanticCategory.TOOL, EventVisibility.USER)
    if isinstance(event, TaskStateChanged):
        return SemanticClassification(
            SemanticCategory.STATE, EventVisibility.USER)
    if isinstance(event, EnvironmentLifecycleChanged):
        return SemanticClassification(
            SemanticCategory.STATE, EventVisibility.OPERATOR)
    if isinstance(event, SandboxDegraded):
        return SemanticClassification(
            SemanticCategory.STATE, EventVisibility.OPERATOR)
    if isinstance(event, RunStarted):
        return SemanticClassification(
            SemanticCategory.STATE, EventVisibility.USER)
    if isinstance(event, RunCancelled):
        return SemanticClassification(
            SemanticCategory.STATE, EventVisibility.USER)
    if isinstance(event, RunFailed):
        return SemanticClassification(
            SemanticCategory.ERROR, EventVisibility.USER)
    if isinstance(event, (
        ApprovalRequested,
        ApprovalResolved,
        PermissionDenied,
        UserInputRequested,
        UserInputResolved,
        SideEffectConfirmationRequired,
    )):
        return SemanticClassification(
            SemanticCategory.APPROVAL, EventVisibility.USER)
    if isinstance(event, SecurityDecisionRecorded):
        return SemanticClassification(
            SemanticCategory.APPROVAL, EventVisibility.OPERATOR)
    if isinstance(event, ArtifactLifecycleChanged):
        return SemanticClassification(
            SemanticCategory.ARTIFACT, EventVisibility.USER)
    if isinstance(event, (ErrorClassified, ErrorOccurred)):
        return SemanticClassification(
            SemanticCategory.ERROR, EventVisibility.USER)
    if isinstance(event, (
        LLMAttemptCompleted,
        UsageUpdated,
        BudgetUpdated,
        BudgetThresholdReached,
        ContextAssembled,
    )):
        return SemanticClassification(
            SemanticCategory.USAGE, EventVisibility.OPERATOR)
    if isinstance(event, AcceptanceEvaluated):
        return SemanticClassification(
            SemanticCategory.PROGRESS, EventVisibility.OPERATOR)
    if isinstance(event, HookTriggered):
        return SemanticClassification(
            SemanticCategory.PROGRESS, EventVisibility.OPERATOR)
    if isinstance(event, RecoveryDecided):
        return SemanticClassification(
            SemanticCategory.PROGRESS, EventVisibility.OPERATOR)
    if isinstance(event, (
        MemoryLoaded,
        MemoryCandidateObserved,
        MemoryWritten,
        KnowledgeLoaded,
    )):
        return SemanticClassification(
            SemanticCategory.PROGRESS, EventVisibility.OPERATOR)
    if isinstance(event, (
        ObservationRecorded,
        ContextManifestCreated,
        ContextDropped,
        ContextWarning,
        ContextMicrocompacted,
        ContextCompressed,
        CompactCheckpointCreated,
        CompactionRehydrated,
        CompactionValidated,
        ContextCheckpointCreated,
        MiddlewareEvaluated,
    )):
        return SemanticClassification(
            SemanticCategory.INTERNAL, EventVisibility.DEBUG)
    if isinstance(event, LLMThinkingDelta):
        return SemanticClassification(
            SemanticCategory.INTERNAL, EventVisibility.DEBUG)
    return SemanticClassification(
        SemanticCategory.INTERNAL, EventVisibility.INTERNAL)


def stable_event_id(
    *,
    session_id: str,
    task_id: str,
    turn_id: str,
    sequence: int,
    event_type: str,
) -> str:
    value = "\x1f".join((
        session_id,
        task_id,
        turn_id,
        str(sequence),
        event_type,
    ))
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def event_cursor(*, task_id: str, turn_id: str, sequence: int) -> str:
    return f"{task_id or turn_id or 'session'}:{sequence}"


def semantic_envelope_fields(
    event: AgentEvent,
    *,
    session_id: str,
    task_id: str,
    turn_id: str,
    sequence: int,
    event_type: str,
) -> dict[str, object]:
    classification = classify_event(event)
    return {
        "event_id": stable_event_id(
            session_id=session_id,
            task_id=task_id,
            turn_id=turn_id,
            sequence=sequence,
            event_type=event_type,
        ),
        "cursor": event_cursor(
            task_id=task_id,
            turn_id=turn_id,
            sequence=sequence,
        ),
        "category": classification.category.value,
        "visibility": classification.visibility.value,
    }


def semantic_result_fields(
    *,
    session_id: str,
    turn_id: str,
    sequence: int,
    subtype: str,
    is_error: bool,
) -> dict[str, object]:
    return {
        "event_id": stable_event_id(
            session_id=session_id,
            task_id="",
            turn_id=turn_id,
            sequence=sequence,
            event_type=f"result:{subtype}",
        ),
        "cursor": event_cursor(
            task_id="",
            turn_id=turn_id,
            sequence=sequence,
        ),
        "category": (
            "state" if subtype == "cancelled"
            else "error" if is_error
            else "text"
        ),
        "visibility": EventVisibility.USER.value,
    }


__all__ = [
    "SemanticClassification",
    "classify_event",
    "event_cursor",
    "semantic_envelope_fields",
    "semantic_result_fields",
    "stable_event_id",
]
