"""Build and validate Action-bound approval previews."""

from __future__ import annotations

import hashlib
import time
from pathlib import Path
from typing import Mapping, Optional

from ..contracts.agent_authority import tool_resource
from ..contracts.approvals import (
    ActionApprovalRequest,
    ActionPreview,
    ActionVerification,
    ApprovalGrant,
    ApprovalScope,
    ApprovalValidation,
    VerificationStatus,
    arguments_digest,
    canonical_approval_digest,
)
from ..contracts.environment import EnvironmentContract
from ..contracts.tool import SideEffectKind, ToolContext, ToolDescriptor
from ..contracts.tool_execution import ActionRequest, ToolExecutionResult
from ..core.messages import ToolCall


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
        tenant_id=str(getattr(ctx.principal, "tenant_id", "") or "local"),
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
        tenant_id=request.tenant_id,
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
    tenant_id: str = "",
    principal_digest: str = "",
    policy_version: str = "",
    delegation_id: str = "",
    delegation_digest: str = "",
) -> ApprovalValidation:
    errors: list[str] = []
    if grant.expired:
        errors.append("审批 Grant 已过期")
    if grant.action_id != action.action_id:
        errors.append("审批 Grant 与 Action id 不一致")
    if grant.arguments_digest and (
        grant.arguments_digest != arguments_digest(action.arguments)
    ):
        errors.append("审批后 Action 参数发生变化")
    if grant.preview_digest and (
        grant.preview_digest != action.preview_digest
    ):
        errors.append("审批预览与待执行 Action 不一致")
    if grant.environment_digest and (
        grant.environment_digest != action.environment_digest
    ):
        errors.append("审批后 Environment 发生变化")
    if grant.actor_id and actor_id and grant.actor_id != actor_id:
        errors.append("审批后调用主体发生变化")
    if grant.tenant_id and tenant_id and grant.tenant_id != tenant_id:
        errors.append("审批后租户发生变化")
    if (
        grant.principal_digest
        and principal_digest
        and grant.principal_digest != principal_digest
    ):
        errors.append("审批后主体身份摘要发生变化")
    if (
        grant.policy_version
        and policy_version
        and grant.policy_version != policy_version
    ):
        errors.append("审批后策略版本发生变化")
    if (
        grant.delegation_id
        and delegation_id
        and grant.delegation_id != delegation_id
    ):
        errors.append("审批后委托关系发生变化")
    if (
        grant.delegation_digest
        and delegation_digest
        and grant.delegation_digest != delegation_digest
    ):
        errors.append("审批后委托合同发生变化")
    workspace_root = action.resource_scope.get("workspace_root")
    current_versions = file_target_versions(
        tuple(grant.target_versions),
        workspace_root=(
            Path(str(workspace_root)) if workspace_root else None),
    )
    if dict(grant.target_versions) != current_versions:
        errors.append("审批后目标对象版本发生变化")
    return ApprovalValidation(
        valid=not errors,
        errors=tuple(errors),
        reapproval_required=bool(errors),
    )


def verify_action_effect(
    action: ActionRequest,
    result: ToolExecutionResult,
) -> ActionVerification:
    side_effect = SideEffectKind(action.side_effect)
    paths = _path_values(action.arguments)
    workspace_root = action.resource_scope.get("workspace_root")
    versions = file_target_versions(
        paths,
        workspace_root=(
            Path(str(workspace_root)) if workspace_root else None),
    )
    if side_effect is SideEffectKind.NONE:
        return ActionVerification(
            action_id=action.action_id,
            status=VerificationStatus.NOT_APPLICABLE,
            target_versions_after=versions,
            evidence={"reason": "no_side_effect"},
        )
    if result.evidence.get("external_verification"):
        verified = bool(result.evidence.get("external_verification"))
        return ActionVerification(
            action_id=action.action_id,
            status=(
                VerificationStatus.VERIFIED
                if verified else VerificationStatus.FAILED
            ),
            target_versions_after=versions,
            evidence={"external_verification": verified},
        )
    if side_effect is SideEffectKind.FILE_MUTATION and versions:
        error_kind = str(result.diagnostics.get("error_kind") or "")
        status = (
            VerificationStatus.INDETERMINATE
            if result.is_error and (
                result.side_effect_observed
                or "timeout" in error_kind
                or "connection" in error_kind
            )
            else VerificationStatus.VERIFIED
            if not result.is_error
            else VerificationStatus.FAILED
        )
        return ActionVerification(
            action_id=action.action_id,
            status=status,
            target_versions_after=versions,
            evidence={
                "kind": "filesystem",
                "paths": list(paths),
            },
        )
    return ActionVerification(
        action_id=action.action_id,
        status=(
            VerificationStatus.INDETERMINATE
            if result.side_effect_observed
            else VerificationStatus.UNVERIFIED
        ),
        evidence={"kind": side_effect.value},
    )


def file_target_versions(
    paths: tuple[str, ...],
    *,
    workspace_root: Optional[Path] = None,
) -> dict[str, str]:
    versions: dict[str, str] = {}
    for raw in paths:
        if not raw:
            continue
        path = Path(raw).expanduser()
        if not path.is_absolute() and workspace_root is not None:
            path = workspace_root / path
        try:
            if not path.exists():
                versions[raw] = "missing"
                continue
            if not path.is_file():
                continue
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    digest.update(chunk)
            versions[raw] = digest.hexdigest()
        except OSError:
            versions[raw] = "unreadable"
    return versions


def action_id_for(turn_id: str, call_id: str, capability_id: str) -> str:
    digest = canonical_approval_digest({
        "turn_id": turn_id,
        "call_id": call_id,
        "capability_id": capability_id,
    })
    return f"action-{digest[:16]}"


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
    if side_effect is SideEffectKind.EXTERNAL_STATE:
        return "high"
    return "medium"


__all__ = [
    "action_id_for",
    "build_action_approval_request",
    "file_target_versions",
    "grant_approval",
    "validate_approval_grant",
    "verify_action_effect",
]
