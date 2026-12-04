"""Governance request and security-decision helpers for tool actions."""

from __future__ import annotations

from typing import Optional

from ....contracts.application import RiskLevel
from ....contracts.agent_identity_lifecycle import AgentIdentityEvidence
from ....contracts.governance import (
    AuditCorrelation,
    GovernanceDecision,
    GovernanceRequest,
    PluginTrustContext,
    PromptReleaseIdentity,
    SandboxProfile,
    SandboxResourceLimits,
    SecurityDecision,
    SecurityDecisionValue,
)
from ....contracts.tool import SideEffectKind, ToolContext, ToolDescriptor, ToolSource
from ....contracts.tool_execution import ActionReversibility, ActionRequest
from ....contracts.security_flow import SecurityProvenance
from ....core.events import ApprovalResolved, SecurityDecisionRecorded
from ....core.messages import ToolCall
from ..assemble.runtime_ports import ToolTurnHostPort


def _security_decision(
    governance: GovernanceDecision,
    tool_call: ToolCall,
    *,
    decision: SecurityDecisionValue,
    policy_id: str,
    approval_id: str = "",
    reason: str = "",
    matched_rule_ids: tuple[str, ...] = (),
) -> SecurityDecision:
    return SecurityDecision(
        policy_id=policy_id,
        policy_version=governance.policy_version.version,
        resource=f"tool:{tool_call.name}",
        action="tool.execute",
        decision=decision,
        reason=reason,
        approval_id=approval_id,
        sandbox_profile=governance.sandbox_profile,
        # 只用真正的 W3C trace id；correlation_id 进 evidence 保持可 join
        trace_id=governance.audit.trace_id,
        evidence={
            "correlation_id": governance.audit.correlation_id,
            "governance_decision_hash": governance.decision_hash,
            "policy_organization": governance.policy_version.organization,
            "policy_digest": governance.policy_version.digest,
            "matched_rule_ids": list(dict.fromkeys(matched_rule_ids)),
        },
    )


async def _emit_security_decision(
    host: ToolTurnHostPort,
    tool_call: ToolCall,
    decision: SecurityDecision,
) -> None:
    await host._emit(SecurityDecisionRecorded(
        tool_call_id=tool_call.id,
        security=decision.to_dict(),
        trace_id=decision.trace_id,
    ))
    if SecurityDecisionValue(decision.decision) is SecurityDecisionValue.DENY:
        await host._emit(ApprovalResolved(
            request_id=decision.approval_id or tool_call.id,
            decision="denied",
            tool_call_id=tool_call.id,
            tool_name=tool_call.name,
            scope="action",
            reason=decision.reason,
            grant_id="",
            revalidation="denied",
        ))


def _governance_request(
    host: ToolTurnHostPort,
    context: ToolContext,
    descriptor: ToolDescriptor,
    tool_call: ToolCall,
    action: Optional[ActionRequest] = None,
) -> GovernanceRequest:
    runtime = context.runtime
    sandbox = context.sandbox
    plugin_name = descriptor.plugin_name or ""
    plugin_required = descriptor.source is ToolSource.PLUGIN
    resolution = host.prompt_profile_resolution
    release_id = str(getattr(resolution, "release_id", "") or "")
    release_hash = str(getattr(resolution, "release_hash", "") or "")
    contract = getattr(host, "agent_contract", None)
    permission_profile = str(
        tool_call.arguments.get("sandbox_permission") or "auto")
    sandbox_limits = getattr(sandbox, "resource_limits", None)
    side_effect = (
        SideEffectKind(action.side_effect).value
        if action is not None else
        SideEffectKind(descriptor.side_effect.kind).value)
    risk = (
        RiskLevel(action.risk).value
        if action is not None else "low")
    reversibility = (
        ActionReversibility(action.reversibility).value
        if action is not None else "reversible")
    grant = runtime.capability_grant
    agent_id = str(
        grant.metadata.get("agent_id")
        if grant is not None else ""
    ).strip()
    identity_registry = context.services.agent_identity_registry
    identity_evidence = (
        identity_registry.evidence(
            agent_id,
            tenant_id=str(
                getattr(context.principal, "tenant_id", "") or ""),
            principal_id=str(
                getattr(context.principal, "subject", "") or ""),
        )
        if identity_registry is not None and agent_id
        else AgentIdentityEvidence()
    )
    return GovernanceRequest(
        identity=context.principal,
        enterprise_policy=context.enterprise_policy,
        runtime=runtime,
        action="tool.execute",
        resource="tool",
        tool_name=tool_call.name,
        tool_arguments=tool_call.arguments,
        workspace_root=context.workspace_root,
        sandbox_profile=SandboxProfile(
            name=f"runtime:{runtime.permission_mode.value}",
            backend=str(getattr(sandbox, "backend", "none")),
            enabled=context.sandbox_enabled,
            network=bool(getattr(sandbox, "network", False)),
            permission_profile=permission_profile,
            resource_limits=SandboxResourceLimits(
                cpu_seconds=getattr(sandbox_limits, "cpu_seconds", None),
                memory_mb=getattr(sandbox_limits, "memory_mb", None),
                storage_mb=getattr(sandbox_limits, "storage_mb", None),
                process_limit=getattr(sandbox_limits, "process_limit", None),
            ),
            environment=context.environment,
        ),
        plugin_trust=PluginTrustContext(
            name=plugin_name,
            required=plugin_required,
            allowed=True,
            trust_status="loaded" if plugin_required else "",
        ),
        prompt_release=PromptReleaseIdentity(
            release_id=release_id,
            release_hash=release_hash,
            required=bool(release_id and release_hash),
        ),
        audit=AuditCorrelation(
            correlation_id=f"{host._current_turn_id}:{tool_call.id}",
            session_id=runtime.session_id or "",
            turn_id=host._current_turn_id,
            request_id=tool_call.id,
        ),
        authority=contract.authority if contract is not None else None,
        mcp_server=descriptor.mcp_server or "",
        tool_source=descriptor.source.value,
        purpose=(
            action.purpose if action is not None else
            f"execute {tool_call.name}"),
        task_stage=(
            action.task_stage if action is not None else ""),
        risk=risk,
        data_sensitivity=descriptor.data_sensitivity,
        side_effect=side_effect,
        reversibility=reversibility,
        target_versions=(
            dict(action.target_versions)
            if action is not None else {}),
        budget_state={},
        historical_approvals=(),
        provenance=(
            action.provenance
            if action is not None else SecurityProvenance()),
        agent_identity=identity_evidence,
        metadata=(
            dict(action.metadata) if action is not None else {}),
    )


__all__ = [
    "_emit_security_decision",
    "_governance_request",
    "_security_decision",
]
