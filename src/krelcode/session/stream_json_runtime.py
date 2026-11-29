"""Encoding helpers for loop runtime control events."""

from __future__ import annotations

from typing import Any, Dict

from ..core.events import (
    ActionInterrupted,
    ActionStateChanged,
    AgentEvent,
    ApprovalResolved,
    ArtifactLifecycleChanged,
    CompactionRehydrated,
    CompactionValidated,
    ContextManifestCreated,
    DirectiveApplied,
    EnvironmentLifecycleChanged,
    ErrorClassified,
    InterruptAcknowledged,
    InterruptRequested,
    MiddlewareEvaluated,
    PlanUpdated,
    ProgressUpdated,
    RecoveryDecided,
    SideEffectConfirmationRequired,
    ShellJobFinished,
    ShellJobOutput,
    ShellJobStarted,
    TaskStateChanged,
    UserSteered,
    UsageUpdated,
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


def job_payload(
    event: ShellJobStarted | ShellJobOutput | ShellJobFinished,
) -> Dict[str, Any]:
    if isinstance(event, ShellJobStarted):
        return {
            "type": "job",
            "subtype": "started",
            "job_id": event.job_id,
            "command": event.command,
            "pid": event.pid,
            "cwd": event.cwd,
        }
    if isinstance(event, ShellJobOutput):
        return {
            "type": "job",
            "subtype": "output_delta",
            "job_id": event.job_id,
            "job_sequence": event.sequence,
            "text": event.text,
        }
    return {
        "type": "job",
        "subtype": "finished",
        "job_id": event.job_id,
        "command": event.command,
        "status": event.status,
        "exit_code": event.exit_code,
        "preview": event.preview,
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
    if isinstance(event, TaskStateChanged):
        return {
            "type": "task",
            "subtype": "state_changed",
            "task_id": event.task_id,
            "task_state": event.state,
            "previous_state": event.previous_state,
            "reason": event.reason,
            "wait_kind": event.wait_kind,
            "resume_token": event.resume_token,
            "checkpoint_id": event.checkpoint_id,
            "metadata": dict(event.metadata),
        }
    if isinstance(event, ProgressUpdated):
        return {
            "type": "progress",
            "subtype": "updated",
            "stage": event.stage,
            "milestone": event.milestone,
            "progress_message": event.message,
            "completed": event.completed,
            "total": event.total,
            "percent": event.percent,
            "step": event.step,
            "metadata": dict(event.metadata),
        }
    if isinstance(event, ApprovalResolved):
        return {
            "type": "approval",
            "subtype": "resolved",
            "request_id": event.request_id,
            "decision": event.decision,
            "tool_call_id": event.tool_call_id,
            "tool_name": event.tool_name,
            "scope": event.scope,
            "approver": event.approver,
            "reason": event.reason,
            "grant_id": event.grant_id,
            "expires_at": event.expires_at,
            "revalidation": event.revalidation,
            "metadata": dict(event.metadata),
        }
    if isinstance(event, ArtifactLifecycleChanged):
        return {
            "type": "artifact",
            "subtype": "changed",
            "artifact_id": event.artifact_id,
            "status": event.status,
            "kind": event.kind,
            "uri": event.uri,
            "media_type": event.media_type,
            "version": event.version,
            "digest": event.digest,
            "size": event.size,
            "task_id": event.task_id,
            "action_id": event.action_id,
            "summary": event.summary,
            "metadata": dict(event.metadata),
        }
    if isinstance(event, EnvironmentLifecycleChanged):
        return {
            "type": "environment",
            "subtype": "lifecycle_changed",
            "environment_id": event.environment_id,
            "action": event.action,
            "state": event.state,
            "task_id": event.task_id,
            "contract_digest": event.contract_digest,
            "backend": event.backend,
            "detail": dict(event.detail),
        }
    if isinstance(event, ErrorClassified):
        return {
            "type": "error",
            "subtype": "classified",
            "category": event.category,
            "code": event.code,
            "error_message": event.message,
            "source": event.source,
            "retryable": event.retryable,
            "retry_after": event.retry_after,
            "side_effect_status": event.side_effect_status,
            "requires_user": event.requires_user,
            "recovery_options": list(event.recovery_options),
            "details": dict(event.details),
        }
    if isinstance(event, UsageUpdated):
        return {
            "type": "usage",
            "subtype": "updated",
            "usage": dict(event.usage),
        }
    return None


__all__ = [
    "compaction_rehydrated_payload",
    "compaction_validated_payload",
    "action_state_payload",
    "context_manifest_payload",
    "extended_runtime_payload",
    "job_payload",
    "middleware_payload",
    "recovery_payload",
]
