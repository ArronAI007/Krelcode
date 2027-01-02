"""Provider-neutral tool execution contracts.

The agent turn layer creates a ``ToolIntent`` and delegates it through an
``ExecutionRuntimePort``.  Concrete runtimes own tool resolution, schema
validation and invocation, then return the same ``ToolExecutionResult`` shape
regardless of whether execution happened locally, through MCP, inside a
Sandbox, or through a remote agent service.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Protocol, Tuple

from .application import RiskLevel
from ..core.prompt_injection import SYSTEM_INSTRUCTION_SENTINEL
from ..core.messages import ToolCall, ToolResultBlock
from .json import JsonObject, ensure_json_object
from .tool import (
    Tool,
    ToolContext,
    ToolDescriptor,
    ToolExecutionRuntime,
    ToolResult,
    SideEffectKind,
    ToolSource,
)
from ..contracts.security_flow import (
    DataClassification,
    OutboundDataDecision,
    OutboundDataDisposition,
    OutboundDataGuardPort,
    OutboundDataPolicy,
    OutboundDataRequest,
    ProvenanceSourceRef,
    SecurityProvenance,
    SecuritySink,
    SensitiveDataInspectorPort,
)
from .context_manifest import ContextManifest
from ..core.redact import redact_obvious_secrets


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
            "capability_version", "actor_id", "purpose",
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


_EXTERNAL_SINKS = frozenset({
    SecuritySink.NETWORK,
    SecuritySink.EXTERNAL_TOOL,
    SecuritySink.EXTERNAL_STATE,
    SecuritySink.SUBAGENT,
})
_UNTRUSTED_TRUST_LEVELS = frozenset({
    "contextual",
    "data",
    "mixed",
    "untrusted",
})


def build_security_provenance(
    manifest: ContextManifest | None,
    sinks: Iterable[SecuritySink | str] = (),
) -> SecurityProvenance:
    """Project context trust into a conservative action provenance record."""

    resolved_sinks = tuple(dict.fromkeys(
        SecuritySink(item) for item in sinks))
    if manifest is None:
        return SecurityProvenance(
            sinks=resolved_sinks,
            provenance_known=False,
            basis="context_manifest_missing",
        )
    untrusted: list[ProvenanceSourceRef] = []
    mixed = False
    for source in manifest.sources:
        trust = source.trust_level.lower()
        if trust == "mixed":
            mixed = True
        if trust not in _UNTRUSTED_TRUST_LEVELS:
            continue
        untrusted.append(ProvenanceSourceRef(
            source_type=source.source_type,
            source_id=source.source_id,
            trust_level=source.trust_level,
            scope=source.scope,
            content_hash=source.content_hash,
        ))
    return SecurityProvenance(
        sinks=resolved_sinks,
        sources=tuple(sorted(
            untrusted,
            key=lambda item: (
                item.source_type, item.source_id, item.content_hash),
        )),
        untrusted_present=bool(untrusted) or mixed,
        provenance_known=not mixed,
        context_manifest_id=manifest.model_call_id,
        context_manifest_digest=manifest.digest,
        basis="context_manifest",
    )


def sinks_for_tool(
    descriptor: ToolDescriptor | None,
    tool_name: str = "",
) -> tuple[SecuritySink, ...]:
    if descriptor is None:
        return ()
    output: list[SecuritySink] = []
    if descriptor.source is ToolSource.SUBAGENT:
        output.append(SecuritySink.SUBAGENT)
    runtime = descriptor.resolved_execution_runtime
    if runtime in {
        ToolExecutionRuntime.MCP,
        ToolExecutionRuntime.REMOTE,
    }:
        output.append(SecuritySink.EXTERNAL_TOOL)
    normalized_name = str(tool_name or "").lower()
    if normalized_name in {
        "web_fetch",
        "web_search",
        "browser_open",
        "browser_click",
        "browser_snapshot",
        "browser_download",
    }:
        output.append(SecuritySink.NETWORK)
    side_effect = SideEffectKind(descriptor.side_effect.kind)
    if side_effect is SideEffectKind.FILE_MUTATION:
        output.append(SecuritySink.FILE_WRITE)
    elif side_effect is SideEffectKind.PROCESS:
        output.append(SecuritySink.PROCESS)
    elif side_effect is SideEffectKind.NETWORK:
        output.append(SecuritySink.NETWORK)
    elif side_effect is SideEffectKind.EXTERNAL_STATE:
        output.append(SecuritySink.EXTERNAL_STATE)
    return tuple(dict.fromkeys(output))


def requires_step_up_for_provenance(
    provenance: SecurityProvenance,
    *,
    require_external: bool = True,
    require_process_or_write: bool = False,
) -> bool:
    if not provenance.untrusted_present:
        return False
    sinks = set(provenance.sinks)
    if require_external and bool(sinks & _EXTERNAL_SINKS):
        return True
    return bool(
        require_process_or_write
        and sinks & {SecuritySink.FILE_WRITE, SecuritySink.PROCESS}
    )


def tool_data_classification(
    descriptor: ToolDescriptor | None,
) -> DataClassification:
    value = str(
        getattr(descriptor, "data_sensitivity", "internal")
        or "internal"
    ).strip().lower()
    try:
        return DataClassification(value)
    except ValueError:
        return DataClassification.INTERNAL


class RuleBasedOutboundDataGuard(OutboundDataGuardPort):
    """Fail-closed local secret-flow guard with an optional local DLP."""

    def __init__(
        self,
        *,
        policy: OutboundDataPolicy | None = None,
        inspector: SensitiveDataInspectorPort | None = None,
        forbidden_fragments: Sequence[str] = (),
    ) -> None:
        self.policy = policy or OutboundDataPolicy()
        self.inspector = inspector
        self.forbidden_fragments = tuple(
            item for item in (
                str(value).strip() for value in forbidden_fragments)
            if item
        )

    async def evaluate(
        self,
        request: OutboundDataRequest,
    ) -> OutboundDataDecision:
        classification = DataClassification(request.classification)
        if classification in self.policy.deny_classifications:
            return OutboundDataDecision(
                disposition=OutboundDataDisposition.DENY,
                reason=(
                    "outbound data classification is not permitted: "
                    f"{classification.value}"),
                matched_categories=(f"classification:{classification.value}",),
                evidence={
                    "channel": request.channel,
                    "destination": request.destination,
                    "policy": self.policy.to_dict(),
                },
            )
        if (
            request.provenance.untrusted_present
            and self.policy.deny_untrusted_to_network
            and request.channel in {
                "web_fetch", "web_search", "mcp_call", "remote_tool",
            }
        ):
            return OutboundDataDecision(
                disposition=OutboundDataDisposition.DENY,
                reason="untrusted context cannot directly drive network egress",
                matched_categories=("provenance:untrusted",),
                evidence={
                    "provenance": request.provenance.to_dict(),
                },
            )
        categories: list[str] = []
        if self.policy.deny_known_secret_patterns:
            text = _payload_text(request.payload)
            if redact_obvious_secrets(text) != text:
                categories.append("secret-pattern")
            if SYSTEM_INSTRUCTION_SENTINEL in text:
                categories.append("system-sentinel-leak")
        for fragment in self.forbidden_fragments:
            if any(fragment in str(value) for value in _payload_values(
                request.payload
            )):
                categories.append("forbidden-fragment")
                break
        if self.inspector is not None:
            try:
                categories.extend(
                    str(item)
                    for item in await self.inspector.classify(request)
                    if str(item).strip()
                )
            except Exception as exc:
                return OutboundDataDecision(
                    disposition=OutboundDataDisposition.DENY,
                    reason=(
                        "local outbound data inspector failed: "
                        f"{type(exc).__name__}"),
                    matched_categories=("inspector-error",),
                    evidence={
                        "channel": request.channel,
                        "destination": request.destination,
                    },
                )
        categories = list(dict.fromkeys(categories))
        if categories:
            return OutboundDataDecision(
                disposition=OutboundDataDisposition.DENY,
                reason=(
                    "outbound payload matched sensitive-data policy: "
                    + ", ".join(categories)),
                matched_categories=tuple(categories),
                evidence={
                    "channel": request.channel,
                    "destination": request.destination,
                    "classification": classification.value,
                },
            )
        if classification in self.policy.approval_classifications:
            return OutboundDataDecision(
                disposition=OutboundDataDisposition.REQUIRE_APPROVAL,
                reason=(
                    "outbound data classification requires approval: "
                    f"{classification.value}"),
                matched_categories=(f"classification:{classification.value}",),
                evidence={
                    "channel": request.channel,
                    "destination": request.destination,
                },
            )
        return OutboundDataDecision(
            disposition=OutboundDataDisposition.ALLOW,
            evidence={
                "channel": request.channel,
                "destination": request.destination,
                "classification": classification.value,
                "untrusted_provenance": request.provenance.untrusted_present,
            },
        )


async def evaluate_outbound(
    guard: OutboundDataGuardPort | None,
    *,
    channel: str,
    destination: str,
    payload: Mapping[str, object],
    tool_name: str,
    task_id: str = "",
    environment_id: str = "",
    classification: DataClassification | str = DataClassification.INTERNAL,
    provenance: SecurityProvenance | None = None,
) -> OutboundDataDecision:
    request = OutboundDataRequest(
        channel=channel,
        destination=destination,
        payload=payload,
        classification=classification,
        tool_name=tool_name,
        task_id=task_id,
        environment_id=environment_id,
        provenance=provenance or SecurityProvenance(),
    )
    return await (guard or RuleBasedOutboundDataGuard()).evaluate(request)


def _payload_values(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Mapping):
        output: list[str] = []
        for key, item in value.items():
            output.append(str(key))
            output.extend(_payload_values(item))
        return tuple(output)
    if isinstance(value, (list, tuple)):
        return tuple(
            text
            for item in value
            for text in _payload_values(item)
        )
    if value is None:
        return ()
    return (str(value),)


def _payload_text(value: Mapping[str, object]) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


__all__ = [
    "ExecutionRuntimePort",
    "ActionPatchOperation",
    "ActionRequest",
    "ActionReversibility",
    "ActionResultStatus",
    "ActionStatePatch",
    "ActionStatus",
    "RuleBasedOutboundDataGuard",
    "ToolExecutionResult",
    "ToolIntent",
    "ToolResolverPort",
    "build_security_provenance",
    "evaluate_outbound",
    "requires_step_up_for_provenance",
    "sinks_for_tool",
    "tool_data_classification",
]
