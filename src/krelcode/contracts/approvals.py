"""Action-scoped preview, approval grant and postcondition contracts."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Protocol

from ..core.messages import ToolCall
from .tool import SideEffectKind, ToolContext
from .tool_execution import ActionRequest, ToolExecutionResult


class ApprovalScope(str, Enum):
    ONCE = "once"
    TASK = "task"
    ACTION_CLASS = "action_class"
    RESOURCE_SCOPE = "resource_scope"
    TIME_BOUNDED = "time_bounded"


class VerificationStatus(str, Enum):
    VERIFIED = "verified"
    UNVERIFIED = "unverified"
    FAILED = "failed"
    INDETERMINATE = "indeterminate"
    NOT_APPLICABLE = "not_applicable"


@dataclass(frozen=True)
class ActionPreview:
    """A bounded, content-light preview bound to one concrete action."""

    preview_id: str
    action_id: str
    summary: str
    resource: str = ""
    arguments_digest: str = ""
    target_versions: Mapping[str, str] = field(default_factory=dict)
    environment_digest: str = ""
    risk: str = "low"
    data_sensitivity: str = "internal"
    side_effect: str = "none"
    reversibility: str = "reversible"
    details: Mapping[str, object] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        for name in (
            "preview_id", "action_id", "summary", "resource",
            "arguments_digest", "environment_digest", "risk",
            "data_sensitivity", "side_effect", "reversibility",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.preview_id or not self.action_id:
            raise ValueError("ActionPreview 缺少 preview/action id")
        object.__setattr__(
            self,
            "target_versions",
            MappingProxyType({
                str(key): str(value)
                for key, value in self.target_versions.items()
            }),
        )
        object.__setattr__(
            self, "details", MappingProxyType(dict(self.details)))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    @property
    def digest(self) -> str:
        return canonical_approval_digest(self.to_dict(include_digest=False))

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        record: dict[str, object] = {
            "preview_id": self.preview_id,
            "action_id": self.action_id,
            "summary": self.summary,
            "resource": self.resource,
            "arguments_digest": self.arguments_digest,
            "target_versions": dict(self.target_versions),
            "environment_digest": self.environment_digest,
            "risk": self.risk,
            "data_sensitivity": self.data_sensitivity,
            "side_effect": self.side_effect,
            "reversibility": self.reversibility,
            "details": dict(self.details),
            "created_at": self.created_at,
        }
        if include_digest:
            record["preview_digest"] = self.digest
        return record

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "ActionPreview":
        versions = raw.get("target_versions")
        return cls(
            preview_id=str(raw.get("preview_id") or ""),
            action_id=str(raw.get("action_id") or ""),
            summary=str(raw.get("summary") or ""),
            resource=str(raw.get("resource") or ""),
            arguments_digest=str(raw.get("arguments_digest") or ""),
            target_versions={
                str(key): str(value)
                for key, value in (
                    versions.items() if isinstance(versions, Mapping) else ()
                )
            },
            environment_digest=str(raw.get("environment_digest") or ""),
            risk=str(raw.get("risk") or "low"),
            data_sensitivity=str(raw.get("data_sensitivity") or "internal"),
            side_effect=str(raw.get("side_effect") or "none"),
            reversibility=str(raw.get("reversibility") or "reversible"),
            details=_mapping(raw.get("details")),
            created_at=_float(raw.get("created_at")),
        )


@dataclass(frozen=True)
class ActionApprovalRequest:
    """Human/system approval request bound to Action, scope and versions."""

    request_id: str
    action_id: str
    tool_name: str
    purpose: str
    preview: ActionPreview
    actor_id: str = ""
    tenant_id: str = ""
    principal_digest: str = ""
    task_id: str = ""
    session_id: str = ""
    trace_id: str = ""
    agent_definition: str = ""
    agent_version: str = ""
    runtime_actor: str = ""
    delegation_id: str = ""
    delegation_digest: str = ""
    capability_version: str = ""
    policy_version: str = ""
    risk: str = "low"
    data_sensitivity: str = "internal"
    side_effect: str = "none"
    reversibility: str = "reversible"
    requested_scope: ApprovalScope | str = ApprovalScope.ONCE
    budget: Mapping[str, object] = field(default_factory=dict)
    failure_policy: str = ""
    compensation: str = ""
    alternatives: tuple[str, ...] = ()
    expires_at: Optional[float] = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "request_id", "action_id", "tool_name", "purpose", "actor_id",
            "tenant_id", "principal_digest", "task_id", "session_id", "trace_id",
            "agent_definition", "agent_version", "runtime_actor",
            "delegation_id", "delegation_digest",
            "capability_version", "policy_version", "risk",
            "data_sensitivity", "side_effect", "reversibility",
            "failure_policy", "compensation",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.request_id or not self.action_id or not self.tool_name:
            raise ValueError("ActionApprovalRequest 缺少请求/action/tool id")
        object.__setattr__(self, "requested_scope", ApprovalScope(self.requested_scope))
        object.__setattr__(
            self,
            "alternatives",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.alternatives
                if str(item).strip()
            )),
        )
        object.__setattr__(self, "budget", MappingProxyType(dict(self.budget)))
        if self.expires_at is not None:
            object.__setattr__(self, "expires_at", float(self.expires_at))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def digest(self) -> str:
        return canonical_approval_digest(self.to_dict(include_digest=False))

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        record: dict[str, object] = {
            "request_id": self.request_id,
            "action_id": self.action_id,
            "tool_name": self.tool_name,
            "purpose": self.purpose,
            "preview": self.preview.to_dict(),
            "actor_id": self.actor_id,
            "tenant_id": self.tenant_id,
            "principal_digest": self.principal_digest,
            "task_id": self.task_id,
            "session_id": self.session_id,
            "trace_id": self.trace_id,
            "agent_definition": self.agent_definition,
            "agent_version": self.agent_version,
            "runtime_actor": self.runtime_actor,
            "delegation_id": self.delegation_id,
            "delegation_digest": self.delegation_digest,
            "capability_version": self.capability_version,
            "policy_version": self.policy_version,
            "risk": self.risk,
            "data_sensitivity": self.data_sensitivity,
            "side_effect": self.side_effect,
            "reversibility": self.reversibility,
            "requested_scope": ApprovalScope(self.requested_scope).value,
            "budget": dict(self.budget),
            "failure_policy": self.failure_policy,
            "compensation": self.compensation,
            "alternatives": list(self.alternatives),
            "expires_at": self.expires_at,
            "metadata": dict(self.metadata),
        }
        if include_digest:
            record["approval_request_digest"] = self.digest
        return record

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
    ) -> "ActionApprovalRequest":
        preview = raw.get("preview")
        if not isinstance(preview, Mapping):
            raise ValueError("ActionApprovalRequest.preview 缺失")
        alternatives = raw.get("alternatives")
        return cls(
            request_id=str(raw.get("request_id") or ""),
            action_id=str(raw.get("action_id") or ""),
            tool_name=str(raw.get("tool_name") or ""),
            purpose=str(raw.get("purpose") or ""),
            preview=ActionPreview.from_mapping(preview),
            actor_id=str(raw.get("actor_id") or ""),
            tenant_id=str(raw.get("tenant_id") or ""),
            principal_digest=str(raw.get("principal_digest") or ""),
            task_id=str(raw.get("task_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            trace_id=str(raw.get("trace_id") or ""),
            agent_definition=str(raw.get("agent_definition") or ""),
            agent_version=str(raw.get("agent_version") or ""),
            runtime_actor=str(raw.get("runtime_actor") or ""),
            delegation_id=str(raw.get("delegation_id") or ""),
            delegation_digest=str(raw.get("delegation_digest") or ""),
            capability_version=str(raw.get("capability_version") or ""),
            policy_version=str(raw.get("policy_version") or ""),
            risk=str(raw.get("risk") or "low"),
            data_sensitivity=str(raw.get("data_sensitivity") or "internal"),
            side_effect=str(raw.get("side_effect") or "none"),
            reversibility=str(raw.get("reversibility") or "reversible"),
            requested_scope=str(raw.get("requested_scope") or "once"),
            budget=_mapping(raw.get("budget")),
            failure_policy=str(raw.get("failure_policy") or ""),
            compensation=str(raw.get("compensation") or ""),
            alternatives=tuple(
                str(item) for item in (
                    alternatives if isinstance(alternatives, list) else ()
                )
            ),
            expires_at=_optional_float(raw.get("expires_at")),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class ApprovalGrant:
    """A granted approval, bound to the preview and current object versions."""

    grant_id: str
    request_id: str
    action_id: str
    approver_id: str
    preview_id: str = ""
    scope: ApprovalScope | str = ApprovalScope.ONCE
    preview_digest: str = ""
    arguments_digest: str = ""
    environment_digest: str = ""
    target_versions: Mapping[str, str] = field(default_factory=dict)
    policy_version: str = ""
    actor_id: str = ""
    tenant_id: str = ""
    principal_digest: str = ""
    delegation_id: str = ""
    delegation_digest: str = ""
    issued_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    single_use: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "grant_id", "request_id", "action_id", "approver_id", "preview_id",
            "preview_digest", "arguments_digest", "environment_digest",
            "policy_version", "actor_id", "tenant_id", "delegation_id",
            "delegation_digest", "principal_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.grant_id:
            object.__setattr__(
                self, "grant_id", f"approval-{uuid.uuid4().hex[:16]}")
        if not self.request_id or not self.action_id or not self.approver_id:
            raise ValueError("ApprovalGrant 缺少 request/action/approver")
        object.__setattr__(self, "scope", ApprovalScope(self.scope))
        object.__setattr__(
            self,
            "target_versions",
            MappingProxyType({
                str(key): str(value)
                for key, value in self.target_versions.items()
            }),
        )
        object.__setattr__(
            self, "issued_at", max(0.0, float(self.issued_at)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        object.__setattr__(self, "single_use", bool(self.single_use))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def expired(self) -> bool:
        return self.expires_at > 0 and time.time() >= self.expires_at

    @property
    def digest(self) -> str:
        return canonical_approval_digest(self.to_dict())

    def to_dict(self) -> dict[str, object]:
        return {
            "grant_id": self.grant_id,
            "request_id": self.request_id,
            "action_id": self.action_id,
            "approver_id": self.approver_id,
            "preview_id": self.preview_id,
            "scope": ApprovalScope(self.scope).value,
            "preview_digest": self.preview_digest,
            "arguments_digest": self.arguments_digest,
            "environment_digest": self.environment_digest,
            "target_versions": dict(self.target_versions),
            "policy_version": self.policy_version,
            "actor_id": self.actor_id,
            "tenant_id": self.tenant_id,
            "principal_digest": self.principal_digest,
            "delegation_id": self.delegation_id,
            "delegation_digest": self.delegation_digest,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "single_use": self.single_use,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "ApprovalGrant":
        versions = raw.get("target_versions")
        return cls(
            grant_id=str(raw.get("grant_id") or ""),
            request_id=str(raw.get("request_id") or ""),
            action_id=str(raw.get("action_id") or ""),
            approver_id=str(raw.get("approver_id") or ""),
            preview_id=str(raw.get("preview_id") or ""),
            scope=str(raw.get("scope") or "once"),
            preview_digest=str(raw.get("preview_digest") or ""),
            arguments_digest=str(raw.get("arguments_digest") or ""),
            environment_digest=str(raw.get("environment_digest") or ""),
            target_versions={
                str(key): str(value)
                for key, value in (
                    versions.items() if isinstance(versions, Mapping) else ()
                )
            },
            policy_version=str(raw.get("policy_version") or ""),
            actor_id=str(raw.get("actor_id") or ""),
            tenant_id=str(raw.get("tenant_id") or ""),
            principal_digest=str(raw.get("principal_digest") or ""),
            delegation_id=str(raw.get("delegation_id") or ""),
            delegation_digest=str(raw.get("delegation_digest") or ""),
            issued_at=_float(raw.get("issued_at")),
            expires_at=_float(raw.get("expires_at")),
            single_use=bool(raw.get("single_use", True)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class ApprovalValidation:
    valid: bool
    errors: tuple[str, ...] = ()
    reapproval_required: bool = False
    checked_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, object]:
        return {
            "valid": self.valid,
            "errors": list(self.errors),
            "reapproval_required": self.reapproval_required,
            "checked_at": self.checked_at,
        }


@dataclass(frozen=True)
class ActionVerification:
    action_id: str
    status: VerificationStatus | str
    target_versions_after: Mapping[str, str] = field(default_factory=dict)
    evidence: Mapping[str, object] = field(default_factory=dict)
    verified_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(self, "action_id", str(self.action_id or ""))
        object.__setattr__(self, "status", VerificationStatus(self.status))
        object.__setattr__(
            self,
            "target_versions_after",
            MappingProxyType({
                str(key): str(value)
                for key, value in self.target_versions_after.items()
            }),
        )
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))
        object.__setattr__(
            self, "verified_at", max(0.0, float(self.verified_at)))

    def to_dict(self) -> dict[str, object]:
        return {
            "action_id": self.action_id,
            "status": VerificationStatus(self.status).value,
            "target_versions_after": dict(self.target_versions_after),
            "evidence": dict(self.evidence),
            "verified_at": self.verified_at,
        }


def canonical_approval_digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


def arguments_digest(arguments: Mapping[str, object]) -> str:
    return canonical_approval_digest(dict(arguments))


def _mapping(value: object) -> Mapping[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _float(value: object) -> float:
    try:
        return float(str(value)) if value not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


def _optional_float(value: object) -> Optional[float]:
    if value in (None, ""):
        return None
    return _float(value)


@dataclass(frozen=True)
class Decision:
    """一次工具调用是否可执行的唯一结果形状。"""

    allowed: bool
    reason: str = ""
    policy_id: str = "runtime-approval"
    approval_id: str = ""
    grant: Optional[ApprovalGrant] = None
    matched_rule_ids: tuple[str, ...] = ()


ALLOW = Decision(True)


def deny(
    reason: str,
    *,
    policy_id: str = "runtime-approval",
    approval_id: str = "",
    matched_rule_ids: tuple[str, ...] = (),
) -> Decision:
    return Decision(
        False, reason, policy_id, approval_id,
        matched_rule_ids=matched_rule_ids)


def with_rule_ids(
    decision: Decision,
    rule_ids: tuple[str, ...],
) -> Decision:
    return replace(
        decision,
        matched_rule_ids=tuple(dict.fromkeys((
            *decision.matched_rule_ids,
            *rule_ids,
        ))),
    )


class ApprovalPolicy(Protocol):
    async def check(self, tool_call: ToolCall, ctx: ToolContext) -> Decision:
        ...

def approval_path_values(arguments: Mapping[str, object]) -> tuple[str, ...]:
    values = []
    for key in ("path", "file_path"):
        value = arguments.get(key)
        if value not in (None, ""):
            values.append(str(value))
    return tuple(dict.fromkeys(values))


def action_id_for(turn_id: str, call_id: str, capability_id: str) -> str:
    digest = canonical_approval_digest({
        "turn_id": turn_id,
        "call_id": call_id,
        "capability_id": capability_id,
    })
    return f"action-{digest[:16]}"


def validate_approval_grant(
    grant: ApprovalGrant,
    action: ActionRequest,
    *,
    current_versions: Mapping[str, str],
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
    if dict(grant.target_versions) != dict(current_versions):
        errors.append("审批后目标对象版本发生变化")
    return ApprovalValidation(
        valid=not errors,
        errors=tuple(errors),
        reapproval_required=bool(errors),
    )


def verify_action_effect(
    action: ActionRequest,
    result: ToolExecutionResult,
    *,
    target_versions_after: Mapping[str, str],
) -> ActionVerification:
    side_effect = SideEffectKind(action.side_effect)
    paths = approval_path_values(action.arguments)
    versions = dict(target_versions_after)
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


__all__ = [
    "ActionApprovalRequest",
    "ApprovalPolicy",
    "ALLOW",
    "Decision",
    "deny",
    "with_rule_ids",
    "ActionPreview",
    "ActionVerification",
    "ApprovalGrant",
    "ApprovalScope",
    "ApprovalValidation",
    "VerificationStatus",
    "action_id_for",
    "approval_path_values",
    "arguments_digest",
    "canonical_approval_digest",
    "validate_approval_grant",
    "verify_action_effect",
]
