"""Runtime-side application and revalidation of Action approval grants."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import Optional, cast

from ....contracts.approvals import ApprovalGrant, ApprovalScope
from ....contracts.approval_consumption import (
    ApprovalConsumptionConflict,
    ApprovalConsumptionStoreError,
    ApprovalGrantConsumptionStatus,
)
from ....contracts.governance import GovernanceDecision, SecurityDecision, SecurityDecisionValue
from ....contracts.tool import (
    ToolContext,
    ToolDescriptor,
    ToolExecutionRuntime,
    ToolSource,
)
from ....contracts.tool_definition_trust import (
    ToolDefinitionTrustDecision,
    ToolDefinitionTrustStatus,
)
from ....contracts.tool_execution import ActionRequest, ToolExecutionResult
from ....contracts.tool_execution import ActionResultStatus, ActionStatus
from ....core.messages import ToolCall
from ....core.events import ApprovalResolved
from ....safety.approval_consumption import InMemoryApprovalGrantConsumptionStore
from ....safety.approval_context import validate_approval_grant
from .tool_governance import _emit_security_decision, _security_decision
from .action_plane import emit_action_state
from ..assemble.runtime_ports import ToolTurnHostPort


async def reject_untrusted_definition(
    host: ToolTurnHostPort,
    definition_decision: Optional[ToolDefinitionTrustDecision],
    governance_decision: GovernanceDecision,
    tool_call: ToolCall,
    descriptor: ToolDescriptor,
    runtime: ToolExecutionRuntime,
) -> Optional[ToolExecutionResult]:
    if (
        definition_decision is None
        or not definition_decision.requires_reauthorization
        or descriptor.source not in {
            ToolSource.PLUGIN,
            ToolSource.MCP,
            ToolSource.SUBAGENT,
        }
    ):
        return None
    status = ToolDefinitionTrustStatus(definition_decision.status)
    reason = (
        "工具定义未通过信任校验（"
        f"{status.value}）："
        f"{definition_decision.reason}；请先审批该工具定义"
    )
    security_decision = _security_decision(
        governance_decision,
        tool_call,
        decision=SecurityDecisionValue.DENY,
        policy_id="tool-definition-trust",
        reason=reason,
    )
    await _emit_security_decision(host, tool_call, security_decision)
    return ToolExecutionResult(
        content=f"操作被安全策略拒绝: {reason}",
        is_error=True,
        runtime=runtime,
        diagnostics={
            "source": descriptor.source.value,
            "runtime": runtime.value,
            "error_kind": "tool_definition_untrusted",
            "tool_definition_status": status.value,
            "security_decision": security_decision.decision_hash,
        },
    )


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
                "approval_consumption_id": (
                    action.approval_consumption_id),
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


def approval_consumption_store_for(policy: object) -> object:
    """Return the host's grant-consumption store.

    Composition configures a durable store on the approval policy; a host with
    no durable store (SDK embedding, test fixture) still has to enforce single
    use, so it falls back to the in-process registry instead of refusing every
    granted action.
    """
    store = getattr(policy, "approval_consumption_store", None)
    return store if store is not None else InMemoryApprovalGrantConsumptionStore()


async def reserve_approval_consumption(
    host: ToolTurnHostPort,
    action: ActionRequest,
    grant: Optional[ApprovalGrant],
    governance_decision: GovernanceDecision,
    tool_call: ToolCall,
    descriptor: ToolDescriptor,
    runtime: ToolExecutionRuntime,
) -> tuple[Optional[ActionRequest], Optional[ToolExecutionResult]]:
    if grant is None or not grant.single_use:
        return action, None
    store = getattr(host, "approval_consumption_store", None)
    reserve = getattr(store, "reserve", None)
    if not callable(reserve):
        return await _approval_consumption_error(
            host,
            tool_call,
            descriptor,
            runtime,
            governance_decision,
            grant,
            "approval consumption store unavailable",
        )
    try:
        consumption = reserve(
            grant_id=grant.grant_id,
            case_id=grant.request_id,
            action_id=action.action_id,
            idempotency_key=action.idempotency_key,
            metadata={
                "tool_call_id": tool_call.id,
                "tool_name": tool_call.name,
                "capability_version": action.capability_version,
                "request_digest": action.arguments_digest,
            },
        )
    except (
        ApprovalConsumptionConflict,
        ApprovalConsumptionStoreError,
    ) as exc:
        return await _approval_consumption_error(
            host,
            tool_call,
            descriptor,
            runtime,
            governance_decision,
            grant,
            str(exc),
        )
    return replace(
        action,
        approval_consumption_id=str(consumption.consumption_id),
    ), None


async def settle_approval_consumption(
    host: ToolTurnHostPort,
    result: ToolExecutionResult,
) -> dict[str, object]:
    store = getattr(host, "approval_consumption_store", None)
    find = getattr(store, "for_action", None)
    settle = getattr(store, "settle", None)
    if (
        not result.action_id
        or not callable(find)
        or not callable(settle)
    ):
        return {}
    consumption = find(result.action_id)
    if consumption is None:
        return {}
    status = (
        ApprovalGrantConsumptionStatus.UNKNOWN_HOLD
        if (
            ActionResultStatus(result.status) is ActionResultStatus.UNKNOWN
            or (result.is_error and result.side_effect_observed)
        )
        else ApprovalGrantConsumptionStatus.RELEASED
        if result.is_error
        else ApprovalGrantConsumptionStatus.CONSUMED
    )
    try:
        updated = settle(
            consumption.grant_id,
            status=status,
            result_digest=hashlib.sha256(
                result.content.encode("utf-8")).hexdigest(),
            side_effect_status=(
                "unknown"
                if status is ApprovalGrantConsumptionStatus.UNKNOWN_HOLD
                else "not_applied" if result.is_error
                else "committed"
            ),
        )
        return cast(dict[str, object], updated.to_dict())
    except Exception as exc:
        return {
            "status": "settlement_error",
            "grant_id": consumption.grant_id,
            "consumption_id": consumption.consumption_id,
            "error_type": type(exc).__name__,
            "side_effect_status": "unknown",
        }


async def _approval_consumption_error(
    host: ToolTurnHostPort,
    tool_call: ToolCall,
    descriptor: ToolDescriptor,
    runtime: ToolExecutionRuntime,
    governance_decision: GovernanceDecision,
    grant: ApprovalGrant,
    reason: str,
) -> tuple[None, ToolExecutionResult]:
    security_decision = _security_decision(
        governance_decision,
        tool_call,
        decision=SecurityDecisionValue.DENY,
        policy_id="approval-consumption",
        approval_id=grant.request_id,
        reason=reason,
    )
    await _emit_security_decision(host, tool_call, security_decision)
    return None, ToolExecutionResult(
        content=f"审批消费失败，已拒绝执行: {reason}",
        is_error=True,
        runtime=runtime,
        diagnostics={
            "source": descriptor.source.value,
            "runtime": runtime.value,
            "error_kind": "approval_consumption_failed",
            "approval_grant_id": grant.grant_id,
            "security_decision": security_decision.decision_hash,
        },
    )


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
    "approval_consumption_store_for",
    "reject_untrusted_definition",
    "reserve_approval_consumption",
    "settle_approval_consumption",
]
