"""Encoding helpers for loop runtime control events."""

from __future__ import annotations

from typing import Any, Dict

from ..core.events import (
    ActionInterrupted,
    ActionStateChanged,
    AgentEvent,
    CompactionRehydrated,
    CompactionValidated,
    ContextManifestCreated,
    DirectiveApplied,
    InterruptAcknowledged,
    InterruptRequested,
    MiddlewareEvaluated,
    PlanUpdated,
    RecoveryDecided,
    SideEffectConfirmationRequired,
    UserSteered,
)


def middleware_payload(event: MiddlewareEvaluated) -> Dict[str, Any]:
    return {
        "type": "middleware",
        "subtype": "evaluated",
        "lifecycle_point": event.lifecycle_point,
        "action": event.action,
        "reason": event.reason,
        "evaluations": [dict(item) for item in event.evaluations],
        "applied_patches": [dict(item) for item in event.applied_patches],
    }


def recovery_payload(event: RecoveryDecided) -> Dict[str, Any]:
    return {
        "type": "recovery",
        "subtype": "decided",
        "failure_class": event.failure_class,
        "strategy": event.strategy,
        "reason": event.reason,
        "retryable": event.retryable,
        "requires_replan": event.requires_replan,
        "requires_user": event.requires_user,
        "attempt": event.attempt,
        "evidence": dict(event.evidence),
    }


def compaction_rehydrated_payload(
    event: CompactionRehydrated,
) -> Dict[str, Any]:
    return {
        "type": "compact",
        "subtype": "rehydrated",
        "trigger": event.trigger,
        "generation": event.generation,
        "report_digest": event.report_digest,
        "files": list(event.files),
        "skills": list(event.skills),
        "omitted_files": [dict(item) for item in event.omitted_files],
        "omitted_skills": [dict(item) for item in event.omitted_skills],
        "file_tokens": event.file_tokens,
        "skill_tokens": event.skill_tokens,
        "total_tokens": event.total_tokens,
    }


def context_manifest_payload(event: ContextManifestCreated) -> Dict[str, Any]:
    return {
        "type": "context",
        "subtype": "manifest",
        "manifest": dict(event.manifest),
    }


def compaction_validated_payload(event: CompactionValidated) -> Dict[str, Any]:
    return {
        "type": "compact",
        "subtype": "validated",
        "quality": dict(event.quality),
    }


def action_state_payload(event: ActionStateChanged) -> Dict[str, Any]:
    return {
        "type": "action",
        "subtype": "state",
        "action_id": event.action_id,
        "status": event.status,
        "capability_id": event.capability_id,
        "state": dict(event.detail),
    }


def extended_runtime_payload(event: AgentEvent) -> Dict[str, Any] | None:
    if isinstance(event, ActionStateChanged):
        return action_state_payload(event)
    if isinstance(event, InterruptRequested):
        return {
            "type": "interrupt",
            "subtype": "requested",
            "request_id": event.request_id,
            "scope": event.scope,
            "task_id": event.task_id,
            "action_id": event.action_id,
            "reason": event.reason,
            "operator": event.operator,
            "force": event.force,
        }
    if isinstance(event, InterruptAcknowledged):
        return {
            "type": "interrupt",
            "subtype": "acknowledged",
            "request_id": event.request_id,
            "scope": event.scope,
            "task_id": event.task_id,
            "action_id": event.action_id,
            "task_preserved": event.task_preserved,
        }
    if isinstance(event, ActionInterrupted):
        return {
            "type": "action",
            "subtype": "interrupted",
            "action_id": event.action_id,
            "tool_call_id": event.tool_call_id,
            "reason": event.reason,
            "request_id": event.request_id,
            "task_preserved": event.task_preserved,
        }
    if isinstance(event, UserSteered):
        return {
            "type": "user",
            "subtype": "steered",
            "content": event.text,
        }
    if isinstance(event, DirectiveApplied):
        return {
            "type": "directive",
            "subtype": "applied",
            "directive_id": event.directive_id,
            "kind": event.kind,
            "status": event.status,
            "plan_revision_id": event.plan_revision_id,
            "requires_reapproval": event.requires_reapproval,
            "evidence": dict(event.evidence),
        }
    if isinstance(event, PlanUpdated):
        payload: Dict[str, Any] = {
            "type": "plan",
            "subtype": "updated",
            "items": list(event.items),
            "active_index": event.active_index,
            "statuses": list(event.statuses),
            "explanation": event.explanation,
        }
        if event.plan_control:
            payload["plan_control"] = dict(event.plan_control)
        return payload
    if isinstance(event, SideEffectConfirmationRequired):
        return {
            "type": "side_effect",
            "subtype": "confirmation_required",
            "effect_id": event.effect_id,
            "task_id": event.task_id,
            "action_id": event.action_id,
            "tool_call_id": event.tool_call_id,
            "kind": event.kind,
            "resource": event.resource,
            "status": event.status,
            "reason": event.reason,
            "evidence": dict(event.evidence),
        }
    return None


__all__ = [
    "compaction_rehydrated_payload",
    "compaction_validated_payload",
    "action_state_payload",
    "context_manifest_payload",
    "extended_runtime_payload",
    "middleware_payload",
    "recovery_payload",
]
