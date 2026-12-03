"""Provider-neutral tool execution contracts.

The agent turn layer creates a ``ToolIntent`` and delegates it through an
``ExecutionRuntimePort``.  Concrete runtimes own tool resolution, schema
validation and invocation, then return the same ``ToolExecutionResult`` shape
regardless of whether execution happened locally, through MCP, inside a
Sandbox, or through a remote agent service.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Protocol, Tuple

from .application import RiskLevel
from ..core.messages import ToolCall, ToolResultBlock
from .json import JsonObject, ensure_json_object
from .tool import (
    Tool,
    ToolContext,
    ToolDescriptor,
    ToolExecutionRuntime,
    ToolResult,
    SideEffectKind,
)
from .security_flow import SecurityProvenance


class ActionStatus(str, Enum):
    REQUESTED = "requested"
    VALIDATED = "validated"
    AUTHORIZED = "authorized"
    WAITING_APPROVAL = "waiting_approval"
    RUNNING = "running"
    ACCEPTED = "accepted"
    WAITING_RESULT = "waiting_result"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    PARTIAL = "partial"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class ActionResultStatus(str, Enum):
    SUCCESS = "success"
    FAILURE = "failure"
    UNKNOWN = "unknown"
    PARTIAL = "partial"
    ACCEPTED = "accepted"
    WAITING_RESULT = "waiting_result"
    CANCELLED = "cancelled"


class ActionReversibility(str, Enum):
    REVERSIBLE = "reversible"
    COMPENSABLE = "compensable"
    IRREVERSIBLE = "irreversible"


@dataclass(frozen=True)
class ActionRequest:
    """Capability-neutral request for one environment-changing action."""

    action_id: str
    capability_id: str
    task_id: str = ""
    parent_event_id: str = ""
    capability_version: str = ""
    arguments: Mapping[str, object] = field(default_factory=dict)
    expected_output_schema: Mapping[str, object] = field(default_factory=dict)
    actor_id: str = ""
    tenant_id: str = ""
    purpose: str = ""
    task_stage: str = ""
    environment: Mapping[str, object] = field(default_factory=dict)
    resource_scope: Mapping[str, object] = field(default_factory=dict)
    side_effect: SideEffectKind | str = SideEffectKind.NONE
    reversibility: ActionReversibility | str = ActionReversibility.REVERSIBLE
    risk: RiskLevel | str = RiskLevel.LOW
    idempotency_key: str = ""
    timeout_seconds: float = 0.0
    requires_approval: bool = False
    audit_required: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)
    preview_id: str = ""
    preview_digest: str = ""
    arguments_digest: str = ""
    environment_digest: str = ""
    target_versions: Mapping[str, str] = field(default_factory=dict)
    approval_grant_id: str = ""
    approval_consumption_id: str = ""
    approval_scope: str = ""
    approval_expires_at: float = 0.0
    provenance: SecurityProvenance = field(
        default_factory=SecurityProvenance)

    def __post_init__(self) -> None:
        for name in (
            "action_id", "capability_id", "task_id", "parent_event_id",
            "capability_version", "actor_id", "tenant_id", "purpose",
            "task_stage", "idempotency_key", "preview_id", "preview_digest",
            "arguments_digest", "environment_digest", "approval_grant_id",
            "approval_consumption_id", "approval_scope",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.action_id or not self.capability_id:
            raise ValueError("ActionRequest 缺少 action_id/capability_id")
        object.__setattr__(self, "side_effect", SideEffectKind(self.side_effect))
        object.__setattr__(
            self, "reversibility", ActionReversibility(self.reversibility))
        object.__setattr__(self, "risk", RiskLevel(self.risk))
        object.__setattr__(
            self, "timeout_seconds",
            max(0.0, float(self.timeout_seconds or 0.0)))
        object.__setattr__(self, "requires_approval", bool(self.requires_approval))
        object.__setattr__(self, "audit_required", bool(self.audit_required))
        object.__setattr__(
            self,
            "approval_expires_at",
            max(0.0, float(self.approval_expires_at or 0.0)),
        )
        if isinstance(self.provenance, Mapping):
            object.__setattr__(
                self,
                "provenance",
                SecurityProvenance.from_dict(self.provenance),
            )
        if not isinstance(self.provenance, SecurityProvenance):
            raise TypeError("ActionRequest.provenance 类型无效")
        for name in (
            "arguments", "expected_output_schema", "environment",
            "resource_scope", "metadata", "target_versions",
        ):
            object.__setattr__(
                self, name, MappingProxyType(dict(getattr(self, name))))

    def to_dict(self) -> dict[str, object]:
        return {
            "action_id": self.action_id,
            "capability_id": self.capability_id,
            "task_id": self.task_id,
            "parent_event_id": self.parent_event_id,
            "capability_version": self.capability_version,
            "arguments": dict(self.arguments),
            "expected_output_schema": dict(self.expected_output_schema),
            "actor_id": self.actor_id,
            "tenant_id": self.tenant_id,
            "purpose": self.purpose,
            "task_stage": self.task_stage,
            "environment": dict(self.environment),
            "resource_scope": dict(self.resource_scope),
            "side_effect": SideEffectKind(self.side_effect).value,
            "reversibility": ActionReversibility(self.reversibility).value,
            "risk": RiskLevel(self.risk).value,
            "idempotency_key": self.idempotency_key,
            "timeout_seconds": self.timeout_seconds,
            "requires_approval": self.requires_approval,
            "audit_required": self.audit_required,
            "metadata": dict(self.metadata),
            "preview_id": self.preview_id,
            "preview_digest": self.preview_digest,
            "arguments_digest": self.arguments_digest,
            "environment_digest": self.environment_digest,
            "target_versions": dict(self.target_versions),
            "approval_grant_id": self.approval_grant_id,
            "approval_consumption_id": self.approval_consumption_id,
            "approval_scope": self.approval_scope,
            "approval_expires_at": self.approval_expires_at,
            "provenance": self.provenance.to_dict(),
        }


@dataclass(frozen=True)
class ActionPatchOperation:
    kind: str
    payload: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", str(self.kind or "").strip())
        if not self.kind:
            raise ValueError("ActionPatchOperation.kind 不能为空")
        object.__setattr__(
            self, "payload", MappingProxyType(dict(self.payload)))


@dataclass(frozen=True)
class ActionStatePatch:
    """Candidate facts that only the Harness may commit to authoritative state."""

    patch_id: str
    action_id: str
    operations: Tuple[ActionPatchOperation, ...] = ()
    base_revision: int = 0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("patch_id", "action_id"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.patch_id or not self.action_id:
            raise ValueError("ActionStatePatch 缺少 patch_id/action_id")
        object.__setattr__(self, "operations", tuple(self.operations))
        object.__setattr__(
            self, "base_revision", max(0, int(self.base_revision)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class ToolIntent:
    """One normalized tool call ready for an execution runtime."""

    call: ToolCall
    descriptor: ToolDescriptor
    parameters: Mapping[str, object]
    context: ToolContext
    action: ActionRequest | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "parameters",
            MappingProxyType(dict(self.parameters)),
        )

    @property
    def runtime(self) -> ToolExecutionRuntime:
        return self.descriptor.resolved_execution_runtime

    @property
    def arguments(self) -> JsonObject:
        return ensure_json_object(
            self.call.arguments, path=f"ToolIntent[{self.call.name}].arguments")


@dataclass(frozen=True)
class ToolExecutionResult:
    """Stable result returned by every execution runtime."""

    content: str
    is_error: bool = False
    data: Mapping[str, object] = field(default_factory=dict)
    blocks: Tuple[ToolResultBlock, ...] = ()
    runtime: ToolExecutionRuntime = ToolExecutionRuntime.LOCAL
    diagnostics: Mapping[str, object] = field(default_factory=dict)
    action_id: str = ""
    status: ActionResultStatus | str = ActionResultStatus.SUCCESS
    raw_result_ref: str = ""
    logs_ref: str = ""
    artifact_refs: Tuple[str, ...] = ()
    error_category: str = ""
    retryable: bool = False
    side_effect_observed: bool = False
    executed_actor: str = ""
    environment: Mapping[str, object] = field(default_factory=dict)
    capability_version: str = ""
    started_at: float = 0.0
    ended_at: float = 0.0
    cost: Mapping[str, object] = field(default_factory=dict)
    state_patch: ActionStatePatch | None = None
    evidence: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "content", str(self.content))
        object.__setattr__(self, "is_error", bool(self.is_error))
        object.__setattr__(self, "blocks", tuple(self.blocks))
        object.__setattr__(self, "runtime", ToolExecutionRuntime(self.runtime))
        object.__setattr__(
            self, "data", MappingProxyType(dict(self.data)))
        object.__setattr__(
            self, "diagnostics", MappingProxyType(dict(self.diagnostics)))
        object.__setattr__(
            self, "status", ActionResultStatus(self.status))
        object.__setattr__(
            self, "artifact_refs", tuple(self.artifact_refs))
        object.__setattr__(
            self, "environment", MappingProxyType(dict(self.environment)))
        object.__setattr__(
            self, "cost", MappingProxyType(dict(self.cost)))
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))

    def to_tool_result(self) -> ToolResult:
        """Adapt to the model/history compatibility DTO."""
        return ToolResult(
            content=self.content,
            is_error=self.is_error,
            data=ensure_json_object(
                dict(self.data), path="ToolExecutionResult.data"),
            blocks=self.blocks,
        )

    @classmethod
    def from_tool_result(
        cls,
        result: ToolResult,
        *,
        runtime: ToolExecutionRuntime,
        diagnostics: Optional[Mapping[str, object]] = None,
        action_id: str = "",
        status: ActionResultStatus | str | None = None,
        state_patch: ActionStatePatch | None = None,
        evidence: Optional[Mapping[str, object]] = None,
    ) -> "ToolExecutionResult":
        return cls(
            content=result.content,
            is_error=result.is_error,
            data=dict(result.data),
            blocks=tuple(result.blocks),
            runtime=runtime,
            diagnostics=diagnostics or {},
            action_id=action_id,
            status=(
                status if status is not None
                else ActionResultStatus.FAILURE
                if result.is_error else ActionResultStatus.SUCCESS
            ),
            state_patch=state_patch,
            evidence=evidence or {},
        )


class ToolResolverPort(Protocol):
    """Resolve an opaque tool instance without exposing registry internals."""

    def get_tool(self, name: str) -> Optional[Tool]: ...


class ExecutionRuntimePort(Protocol):
    """Execute a normalized intent and return a normalized result."""

    def supports(self, intent: ToolIntent) -> bool: ...

    async def execute(self, intent: ToolIntent) -> ToolExecutionResult: ...


__all__ = [
    "ExecutionRuntimePort",
    "ActionPatchOperation",
    "ActionRequest",
    "ActionReversibility",
    "ActionResultStatus",
    "ActionStatePatch",
    "ActionStatus",
    "ToolExecutionResult",
    "ToolIntent",
    "ToolResolverPort",
]
