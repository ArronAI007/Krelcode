"""Runtime-side application and revalidation of Action approval grants."""

from __future__ import annotations

from dataclasses import replace
from typing import Optional

from ...contracts.approvals import ApprovalGrant, ApprovalScope
from ...contracts.governance import (
    GovernanceDecision,
    SecurityDecision,
    SecurityDecisionValue,
)
from ...contracts.tool import ToolContext, ToolDescriptor, ToolExecutionRuntime
from ...contracts.tool_execution import ActionRequest, ToolExecutionResult
from ...contracts.tool_execution import ActionResultStatus, ActionStatus
from ...core.messages import ToolCall
from ...core.events import ApprovalResolved
from ...safety.approval_context import validate_approval_grant
from .tool_governance import _emit_security_decision, _security_decision
from .action_plane import emit_action_state
from .runtime_ports import ToolTurnHostPort


async def apply_action_approval(
    host: ToolTurnHostPort,
    action: ActionRequest,
    grant: ApprovalGrant,
    governance_decision: GovernanceDecision,
    tool_call: ToolCall,
    descriptor: ToolDescriptor,
    runtime: ToolExecutionRuntime,
    context: ToolContext,
) -> tuple[Optional[ActionRequest], Optional[ToolExecutionResult]]:
    approved_action = replace(
        action,
        preview_id=grant.preview_id,
        preview_digest=grant.preview_digest,
        arguments_digest=grant.arguments_digest,
        environment_digest=grant.environment_digest,
        target_versions=dict(grant.target_versions),
        approval_grant_id=grant.grant_id,
        approval_scope=ApprovalScope(grant.scope).value,
        approval_expires_at=grant.expires_at,
    )
    validation = validate_approval_grant(
        grant,
        approved_action,
        actor_id=str(
            getattr(context.principal, "subject", "") or ""),
        tenant_id=str(
            getattr(context.principal, "tenant_id", "") or ""),
        principal_digest=context.principal_digest,
        policy_version=(
            governance_decision.security_decision.policy_version),
        delegation_id=context.delegation_id,
        delegation_digest=context.delegation_digest,
    )
    if validation.valid:
        return approved_action, None
    case_store = getattr(host, "approval_case_store", None)
    reapproval = getattr(case_store, "reapproval", None)
    if callable(reapproval):
        try:
            reapproval(grant.request_id, "; ".join(validation.errors))
        except KeyError:
            pass
    security_decision = _security_decision(
        governance_decision,
        tool_call,
        decision=SecurityDecisionValue.DENY,
        policy_id="approval-revalidation",
        approval_id=grant.request_id,
        reason="; ".join(validation.errors),
    )
    await _emit_security_decision(host, tool_call, security_decision)
    return None, ToolExecutionResult(
        content="审批已失效，请重新审批: " + "; ".join(validation.errors),
        is_error=True,
        runtime=runtime,
        diagnostics={
            "source": descriptor.source.value,
            "runtime": runtime.value,
            "error_kind": "approval_stale",
            "approval_grant_id": grant.grant_id,
            "security_decision": security_decision.decision_hash,
        },
    )


async def emit_authorized_action(
    host: ToolTurnHostPort,
    action: Optional[ActionRequest],
    security_decision: SecurityDecision,
    grant: Optional[ApprovalGrant],
) -> SecurityDecision:
    if grant is not None:
        security_decision = replace(
            security_decision,
            evidence={
                **dict(getattr(security_decision, "evidence", {})),
                "approval_grant": grant.to_dict(),
            },
        )
    if action is not None:
        await emit_action_state(
            host, action, ActionStatus.AUTHORIZED,
            detail={
                "approval_grant_id": (
                    grant.grant_id if grant is not None else ""),
                "approval_scope": (
                    ApprovalScope(grant.scope).value
                    if grant is not None else ""),
            })
        if security_decision.approval_id:
            await host._emit(ApprovalResolved(
                request_id=security_decision.approval_id,
                decision="approved",
                tool_call_id=str(
                    action.metadata.get("tool_call_id") or ""),
                tool_name=action.capability_id,
                scope=(
                    ApprovalScope(grant.scope).value
                    if grant is not None else "action"),
                approver=grant.approver_id if grant is not None else "",
                reason=security_decision.reason,
                grant_id=grant.grant_id if grant is not None else "",
                expires_at=grant.expires_at if grant is not None else 0.0,
                revalidation="passed",
            ))
    return security_decision


def action_final_status(
    status: ActionResultStatus | str,
) -> ActionStatus:
    normalized = ActionResultStatus(status)
    return {
        ActionResultStatus.SUCCESS: ActionStatus.SUCCEEDED,
        ActionResultStatus.FAILURE: ActionStatus.FAILED,
        ActionResultStatus.PARTIAL: ActionStatus.PARTIAL,
        ActionResultStatus.ACCEPTED: ActionStatus.ACCEPTED,
        ActionResultStatus.WAITING_RESULT: ActionStatus.WAITING_RESULT,
        ActionResultStatus.CANCELLED: ActionStatus.CANCELLED,
        ActionResultStatus.UNKNOWN: ActionStatus.UNKNOWN,
    }[normalized]


__all__ = [
    "action_final_status",
    "apply_action_approval",
    "emit_authorized_action",
]
