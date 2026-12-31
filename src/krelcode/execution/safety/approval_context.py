"""Build and validate Action-bound approval previews."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Mapping, Optional

from krelcode.contracts.agent_authority import tool_resource
from krelcode.contracts.approvals import ActionApprovalRequest, ActionPreview, ActionVerification, ApprovalGrant, ApprovalScope, ApprovalValidation, VerificationStatus, action_id_for, approval_path_values, arguments_digest, canonical_approval_digest, validate_approval_grant as _validate_approval_grant_pure, verify_action_effect as _verify_action_effect_pure
from krelcode.contracts.environment import EnvironmentContract
from krelcode.contracts.tool import SideEffectKind, ToolContext, ToolDescriptor
from krelcode.contracts.tool_execution import ActionRequest, ToolExecutionResult
from krelcode.core.commands import RISK_ALLOW, classify_command
from krelcode.core.fsutils import file_target_versions
from krelcode.core.messages import ToolCall


def build_action_approval_request(
    tool_call: ToolCall,
    ctx: ToolContext,
    reason: str,
) -> ActionApprovalRequest:
    descriptor = ctx.tool_descriptor or ToolDescriptor()
    action_id = action_id_for(
        ctx.runtime.turn_id or "turn",
        tool_call.id or tool_call.name,
        tool_call.name,
    )
    resource = tool_resource(
        tool_call.name,
        tool_call.arguments,
        descriptor.mcp_server or "",
    )
    contract = _environment_contract(ctx)
    target_versions = file_target_versions(
        _path_values(tool_call.arguments),
        workspace_root=ctx.workspace_root,
    )
    side_effect = SideEffectKind(descriptor.side_effect.kind)
    reversibility = (
        "reversible"
        if descriptor.side_effect.replay_safe
        and descriptor.side_effect.idempotent
        else "compensable"
        if descriptor.side_effect.compensation
        else "irreversible"
    )
    risk = _risk_for_side_effect(side_effect, descriptor.read_only)
    if risk == "high" and tool_call.name in {
        "run_command", "bash", "shell", "exec",
    }:
        command = str(tool_call.arguments.get("command") or "")
        if command.strip():
            dialect = getattr(
                getattr(ctx.sandbox, "process_platform", None),
                "shell_dialect", "posix",
            )
            command_risk, _ = classify_command(
                command, shell_dialect=str(dialect or "posix"))
            if command_risk == RISK_ALLOW:
                risk = "low"
    digest = arguments_digest(tool_call.arguments)
    preview = ActionPreview(
        preview_id=f"preview-{action_id.removeprefix('action-')}",
        action_id=action_id,
        summary=f"{tool_call.name} · {resource}",
        resource=resource,
        arguments_digest=digest,
        target_versions=target_versions,
        environment_digest=contract.digest if contract is not None else "",
        risk=risk,
        data_sensitivity=str(
            getattr(descriptor, "data_sensitivity", "") or "internal"),
        side_effect=side_effect.value,
        reversibility=reversibility,
        details={
            "reason": reason,
            "argument_keys": sorted(str(key) for key in tool_call.arguments),
            "compensation": descriptor.side_effect.compensation,
            "preflight_check": descriptor.side_effect.preflight_check,
        },
    )
    governance = ctx.governance_decision
    return ActionApprovalRequest(
        request_id=str(tool_call.id or action_id),
        action_id=action_id,
        tool_name=tool_call.name,
        purpose=f"执行 {tool_call.name} 以完成当前任务",
        preview=preview,
        actor_id=str(getattr(ctx.principal, "subject", "") or "local"),
        
        principal_digest=ctx.principal_digest,
        task_id=ctx.runtime.turn_id or "",
        session_id=ctx.runtime.session_id or "",
        trace_id=(
            governance.security_decision.trace_id
            if governance is not None else ""),
        agent_definition=str(descriptor.source.value),
        agent_version=descriptor.version,
        runtime_actor=str(getattr(ctx.principal, "subject", "") or "local"),
        delegation_id=ctx.delegation_id,
        delegation_digest=ctx.delegation_digest,
        capability_version=descriptor.version,
        policy_version=(
            governance.security_decision.policy_version
            if governance is not None else ""),
        risk=risk,
        data_sensitivity=preview.data_sensitivity,
        side_effect=side_effect.value,
        reversibility=reversibility,
        requested_scope=ApprovalScope.ONCE,
        budget=dict(getattr(governance, "evidence", {}) or {}),
        failure_policy="stop_on_failure",
        compensation=descriptor.side_effect.compensation,
        alternatives=(
            "拒绝并改用参数范围更窄的工具",
            "先执行只读 Preview 后重新审批",
        ),
        expires_at=time.time() + 300,
        metadata={"principal_digest": ctx.principal_digest},
    )


def grant_approval(
    request: ActionApprovalRequest,
    *,
    approver_id: str,
    scope: ApprovalScope | str = ApprovalScope.ONCE,
    ttl_seconds: int = 300,
    metadata: Optional[Mapping[str, object]] = None,
) -> ApprovalGrant:
    now = time.time()
    return ApprovalGrant(
        grant_id="",
        request_id=request.request_id,
        action_id=request.action_id,
        approver_id=str(approver_id or "interactive-user"),
        preview_id=request.preview.preview_id,
        scope=scope,
        preview_digest=request.preview.digest,
        arguments_digest=request.preview.arguments_digest,
        environment_digest=request.preview.environment_digest,
        target_versions=dict(request.preview.target_versions),
        policy_version=request.policy_version,
        actor_id=request.actor_id,
        principal_digest=request.principal_digest,
        delegation_id=request.delegation_id,
        delegation_digest=request.delegation_digest,
        issued_at=now,
        expires_at=now + max(1, int(ttl_seconds)),
        single_use=ApprovalScope(scope) is ApprovalScope.ONCE,
        metadata={
            "request_digest": request.digest,
            **dict(metadata or {}),
        },
    )


def validate_approval_grant(
    grant: ApprovalGrant,
    action: ActionRequest,
    *,
    actor_id: str = "",
    principal_digest: str = "",
    policy_version: str = "",
    delegation_id: str = "",
    delegation_digest: str = "",
) -> ApprovalValidation:
    workspace_root = action.resource_scope.get("workspace_root")
    current_versions = file_target_versions(
        tuple(grant.target_versions),
        workspace_root=(
            Path(str(workspace_root)) if workspace_root else None),
    )
    return _validate_approval_grant_pure(
        grant,
        action,
        current_versions=current_versions,
        actor_id=actor_id,
        principal_digest=principal_digest,
        policy_version=policy_version,
        delegation_id=delegation_id,
        delegation_digest=delegation_digest,
    )


def verify_action_effect(
    action: ActionRequest,
    result: ToolExecutionResult,
) -> ActionVerification:
    workspace_root = action.resource_scope.get("workspace_root")
    versions = file_target_versions(
        approval_path_values(action.arguments),
        workspace_root=(
            Path(str(workspace_root)) if workspace_root else None),
    )
    return _verify_action_effect_pure(
        action,
        result,
        target_versions_after=versions,
    )


def _path_values(arguments: Mapping[str, object]) -> tuple[str, ...]:
    values = []
    for key in ("path", "file_path"):
        value = arguments.get(key)
        if value not in (None, ""):
            values.append(str(value))
    return tuple(dict.fromkeys(values))


def _environment_contract(ctx: ToolContext) -> Optional[EnvironmentContract]:
    if ctx.environment is not None:
        return ctx.environment
    governance = ctx.governance_decision
    if governance is None:
        return None
    return governance.sandbox_profile.environment


def _risk_for_side_effect(
    side_effect: SideEffectKind,
    read_only: bool,
) -> str:
    if read_only or side_effect is SideEffectKind.NONE:
        return "low"
    if side_effect is SideEffectKind.FILE_MUTATION:
        return "medium"
    return "high"


__all__ = [
    "build_action_approval_request",
    "grant_approval",
    "validate_approval_grant",
    "verify_action_effect",
]
