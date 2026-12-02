"""Policy-enforcement contracts for LLM, MCP and Agent gateways.

The three gateway layers deliberately have different governance subjects:

* LLM gateway: one model request (route, cost, token rate and fallback).
* MCP gateway: one MCP tool call (server/tool ACL, credentials and audit).
* Agent gateway: one task (tenant concurrency, agent route and task budget).

Sharing identity and correlation fields does not mean sharing quotas.  A
tool call must never consume a model-token budget, and a task tenant quota must
not silently override a tool permission decision.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Protocol

from ..core.messages import ImageRef
from .attribution import UsageAttribution, stable_project_id
from .application import ApplicationRequest, TaskBudget
from .agent import AgentContract
from .budget import (
    BillingEstimate,
    BudgetGrant,
    BudgetGuarantee,
    BudgetOverage,
    BudgetReconciliationPort,
    BudgetReconciliationRecord,
    BudgetScopeRef,
    PriceVersion,
)
from .gateway_routing import (
    AdaptiveEndpointSelectionPolicy,
    EndpointRouteDecision,
    ModelAlias,
    ModelRouteCandidate,
    ModelRouteDecision,
    ModelRouteRejection,
    ModelRouteTarget,
)
from .gateway_routing_policy import StepRoutingOutcome
from .outcome import BusinessOutcome
from .principal import VerifiedPrincipal
from .gateway_reliability import (
    GatewayRecoveryEvent,
    GatewayRecoveryEventKind,
    LLMCallBudget,
    LLMErrorClassification,
    LLMErrorKind,
    LLMRecoveryAction,
    LLMRecoveryDecision,
)
from .mcp_context import (
    CallerIdentity,
    MCPProtocolContext,
)
from .mcp_task import MCPTaskHandle
from .trace import TraceContext


class GatewayLayer(str, Enum):
    LLM = "llm"
    MCP = "mcp"
    AGENT = "agent"


class GatewayDependencyMode(str, Enum):
    BEST_EFFORT = "best_effort"
    STRICT = "strict"


class QuotaReservationStatus(str, Enum):
    RESERVED = "reserved"
    SETTLED = "settled"
    RELEASED = "released"
    UNKNOWN = "unknown"
    UNKNOWN_HOLD = "unknown_hold"


class QuotaReservationScope(str, Enum):
    REQUEST = "request"
    ATTEMPT = "attempt"


class QuotaReservationDenied(Exception):
    """Atomic request admission was refused by a quota implementation."""

    def __init__(self, decision: GatewayDecision) -> None:
        self.decision = decision
        super().__init__(decision.reason or "quota request denied")


@dataclass(frozen=True)
class GatewayCorrelation:
    request_id: str
    call_id: str = ""
    task_id: str = ""
    turn_id: str = ""
    trace_id: str = ""
    agent_id: str = ""
    principal_id: str = ""
    workload_id: str = ""
    tool_call_id: str = ""
    session_id: str = ""
    execution_id: str = ""
    workspace_id: str = ""
    tenant_id: str = ""
    project_id: str = ""
    team_id: str = ""
    root_task_id: str = ""
    work_item_id: str = ""
    task_run_id: str = ""
    authority_digest: str = ""
    authority_boundary_id: str = ""

    def __post_init__(self) -> None:
        for name in (
            "request_id",
            "call_id",
            "task_id",
            "turn_id",
            "trace_id",
            "agent_id",
            "principal_id",
            "workload_id",
            "tool_call_id",
            "session_id",
            "execution_id",
            "workspace_id",
            "tenant_id",
            "project_id",
            "team_id",
            "root_task_id",
            "work_item_id",
            "task_run_id",
            "authority_digest",
            "authority_boundary_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.request_id:
            raise ValueError("GatewayCorrelation.request_id 不能为空")
        if not self.call_id:
            object.__setattr__(self, "call_id", self.request_id)

    def to_dict(self) -> dict[str, str]:
        return {
            "request_id": self.request_id,
            "call_id": self.call_id,
            "task_id": self.task_id,
            "turn_id": self.turn_id,
            "trace_id": self.trace_id,
            "agent_id": self.agent_id,
            "principal_id": self.principal_id,
            "workload_id": self.workload_id,
            "tool_call_id": self.tool_call_id,
            "session_id": self.session_id,
            "execution_id": self.execution_id,
            "workspace_id": self.workspace_id,
            "tenant_id": self.tenant_id,
            "project_id": self.project_id,
            "team_id": self.team_id,
            "root_task_id": self.root_task_id,
            "work_item_id": self.work_item_id,
            "task_run_id": self.task_run_id,
            "authority_digest": self.authority_digest,
            "authority_boundary_id": self.authority_boundary_id,
        }


@dataclass(frozen=True)
class GatewayContext:
    """Identity, tenant and budget shared by every gateway layer."""

    request_id: str
    tenant_id: str = "local"
    principal_id: str = "local"
    budget: TaskBudget = field(default_factory=TaskBudget)
    metadata: Mapping[str, object] = field(default_factory=dict)
    session_id: str = ""
    turn_id: str = ""
    step_id: str = ""
    task_id: str = ""
    execution_id: str = ""
    workspace_id: str = ""
    agent_id: str = ""
    tool_call_id: str = ""
    project_id: str = ""
    attribution: UsageAttribution = field(
        default_factory=UsageAttribution)
    trace_id: str = ""
    traceparent: str = ""
    trace_state: Mapping[str, str] = field(default_factory=dict)
    call_budget: Optional[LLMCallBudget] = None
    verified_principal: Optional[VerifiedPrincipal] = None

    def __post_init__(self) -> None:
        for name in (
            "request_id",
            "tenant_id",
            "principal_id",
            "session_id",
            "turn_id",
            "step_id",
            "task_id",
            "execution_id",
            "workspace_id",
            "agent_id",
            "tool_call_id",
            "project_id",
            "trace_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if self.traceparent:
            trace = TraceContext.from_traceparent(
                self.traceparent, trace_state=self.trace_state)
            trace_id = trace.trace_id
            trace_state = dict(trace.trace_state)
            traceparent = trace.traceparent
        elif self.trace_id:
            trace = TraceContext.new_root(seed=self.trace_id)
            trace_id = trace.trace_id
            trace_state = dict(self.trace_state)
            traceparent = trace.traceparent
        else:
            trace_id = ""
            trace_state = dict(self.trace_state)
            traceparent = ""
        object.__setattr__(self, "trace_id", trace_id)
        object.__setattr__(self, "traceparent", traceparent)
        object.__setattr__(
            self, "trace_state", MappingProxyType(trace_state))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def as_dict(self) -> dict[str, object]:
        return {
            "request_id": self.request_id,
            "tenant_id": self.tenant_id,
            "principal_id": self.principal_id,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "step_id": self.step_id,
            "task_id": self.task_id,
            "execution_id": self.execution_id,
            "workspace_id": self.workspace_id,
            "agent_id": self.agent_id,
            "tool_call_id": self.tool_call_id,
            "project_id": self.project_id,
            "usage_attribution": self.usage_attribution().to_dict(),
            "trace_id": self.trace_id,
            "traceparent": self.traceparent,
            "trace_state": dict(self.trace_state),
            "budget": self.budget.to_dict(),
            "call_budget": (
                self.call_budget.to_dict()
                if self.call_budget is not None else None
            ),
            "verified_principal": (
                self.verified_principal.to_dict()
                if self.verified_principal is not None else None),
        }

    def usage_attribution(
        self,
        *,
        task_id: str = "",
        agent_id: str = "",
        workload_id: str = "",
        task_type: str = "",
        business_task_id: str = "",
        runtime_execution_id: str = "",
    ) -> UsageAttribution:
        explicit_project_id = (
            stable_project_id(
                self.workspace_id or ".",
                self.attribution.project_id,
            )
            if self.attribution.project_id else ""
        )
        return UsageAttribution(
            principal_id=self.principal_id,
            tenant_id=self.tenant_id,
            organization_id=str(
                self.metadata.get("organization_id") or ""),
            project_id=(
                stable_project_id(
                    self.workspace_id or ".", self.project_id)
                if self.project_id or self.workspace_id else ""
            ),
            workspace_id=self.workspace_id,
            agent_id=agent_id or self.agent_id,
            workload_id=(
                workload_id
                or str(self.metadata.get("workload_id") or "")
            ),
            task_id=business_task_id or task_id or self.task_id,
            task_type=task_type,
            business_task_id=(
                business_task_id or task_id or self.task_id),
            runtime_execution_id=(
                runtime_execution_id or self.execution_id),
            attribution_status=(
                "attributed"
                if business_task_id or task_id or self.task_id
                else "unattributed"
            ),
        ).merged(
            project_id=stable_project_id(
                self.workspace_id or ".",
                self.attribution.project_id,
            ) if explicit_project_id else "",
            workspace_id=self.attribution.workspace_id,
            agent_id=self.attribution.agent_id,
            workload_id=self.attribution.workload_id,
            task_id=self.attribution.task_id,
            task_type=self.attribution.task_type,
            business_task_id=self.attribution.business_task_id,
            runtime_execution_id=(
                self.attribution.runtime_execution_id
                or self.execution_id),
            attribution_status=self.attribution.attribution_status,
        )

    def correlation(
        self,
        *,
        task_id: str = "",
        agent_id: str = "",
        tool_call_id: str = "",
        execution_id: str = "",
        workspace_id: str = "",
    ) -> GatewayCorrelation:
        attribution = self.usage_attribution(
            task_id=task_id,
            agent_id=agent_id,
            runtime_execution_id=execution_id,
        )
        return GatewayCorrelation(
            request_id=self.request_id,
            call_id=(
                self.call_budget.call_id
                if self.call_budget is not None else self.request_id
            ),
            task_id=attribution.task_id,
            turn_id=self.turn_id,
            trace_id=self.trace_id,
            agent_id=attribution.agent_id,
            principal_id=attribution.principal_id,
            workload_id=attribution.workload_id,
            tool_call_id=tool_call_id or self.tool_call_id,
            session_id=self.session_id,
            execution_id=execution_id or self.execution_id,
            workspace_id=workspace_id or self.workspace_id,
            tenant_id=attribution.tenant_id,
            project_id=attribution.project_id,
            team_id=str(self.metadata.get("team_id") or ""),
            root_task_id=str(
                self.metadata.get("team_root_task_id")
                or self.metadata.get("root_task_id") or ""),
            work_item_id=str(
                self.metadata.get("team_work_item_id") or ""),
            task_run_id=str(
                self.metadata.get("team_work_item_run_id") or ""),
            authority_digest=str(
                self.metadata.get("team_authority_digest")
                or self.metadata.get("authority_digest") or ""),
            authority_boundary_id=str(
                self.metadata.get("team_authority_boundary_id") or ""),
        )


@dataclass(frozen=True)
class GatewayDecision:
    layer: GatewayLayer
    allowed: bool
    reason: str = ""
    route: str = ""
    quota_remaining: Optional[int] = None
    metadata: Mapping[str, object] = field(default_factory=dict)
    budget_guarantee: BudgetGuarantee | str = BudgetGuarantee.SOFT_BUDGET

    def __post_init__(self) -> None:
        object.__setattr__(self, "layer", GatewayLayer(self.layer))
        object.__setattr__(self, "allowed", bool(self.allowed))
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(self, "route", str(self.route or "").strip())
        if self.quota_remaining is not None:
            object.__setattr__(
                self, "quota_remaining", max(0, int(self.quota_remaining)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        object.__setattr__(
            self,
            "budget_guarantee",
            BudgetGuarantee(self.budget_guarantee),
        )


@dataclass(frozen=True)
class LLMGatewayRequest:
    context: GatewayContext
    model: str = ""
    provider: str = ""
    estimated_input_tokens: int = 0
    metadata: Mapping[str, object] = field(default_factory=dict)
    estimated_output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    required_capabilities: tuple[str, ...] = ()
    call_budget: Optional[LLMCallBudget] = None
    max_billable_tokens: Optional[int] = None
    max_billable_cost_usd: Optional[float] = None
    budget_guarantee: BudgetGuarantee | str = BudgetGuarantee.SOFT_BUDGET
    budget_scopes: tuple[BudgetScopeRef, ...] = ()
    billing_estimate: Optional[BillingEstimate] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "model", str(self.model or "").strip())
        object.__setattr__(self, "provider", str(self.provider or "").strip())
        object.__setattr__(
            self,
            "estimated_input_tokens",
            max(0, int(self.estimated_input_tokens)),
        )
        object.__setattr__(
            self,
            "estimated_output_tokens",
            max(0, int(self.estimated_output_tokens)),
        )
        object.__setattr__(
            self,
            "estimated_cost_usd",
            max(0.0, float(self.estimated_cost_usd)),
        )
        object.__setattr__(
            self,
            "required_capabilities",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.required_capabilities
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        object.__setattr__(
            self,
            "budget_guarantee",
            BudgetGuarantee(self.budget_guarantee),
        )
        if self.max_billable_tokens is not None:
            object.__setattr__(
                self,
                "max_billable_tokens",
                max(0, int(self.max_billable_tokens)),
            )
        if self.max_billable_cost_usd is not None:
            object.__setattr__(
                self,
                "max_billable_cost_usd",
                max(0.0, float(self.max_billable_cost_usd)),
            )
        object.__setattr__(
            self, "budget_scopes", tuple(self.budget_scopes))


@dataclass(frozen=True)
class LLMGatewayRoute:
    provider_name: str
    model: str
    fallback_providers: tuple[str, ...] = ()
    decision: Optional[GatewayDecision] = None
    model_route: Optional[ModelRouteDecision] = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "provider_name", str(self.provider_name or "").strip())
        object.__setattr__(self, "model", str(self.model or "").strip())
        object.__setattr__(
            self,
            "fallback_providers",
            tuple(
                dict.fromkeys(
                    str(name).strip()
                    for name in self.fallback_providers
                    if str(name).strip()
                )
            ),
        )


@dataclass(frozen=True)
class MCPGatewayRequest:
    context: GatewayContext
    server: str
    tool: str
    arguments: Mapping[str, object] = field(default_factory=dict)
    remote_tool: str = ""
    tool_call_id: str = ""
    caller_identity: Optional[CallerIdentity] = None
    protocol_context: Optional[MCPProtocolContext] = None
    credential: object | None = field(
        default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "server", str(self.server or "").strip())
        object.__setattr__(self, "tool", str(self.tool or "").strip())
        if not self.server:
            raise ValueError("MCPGatewayRequest.server 不能为空")
        if not self.tool:
            raise ValueError("MCPGatewayRequest.tool 不能为空")
        object.__setattr__(
            self, "remote_tool", str(self.remote_tool or "").strip())
        object.__setattr__(
            self, "tool_call_id", str(
                self.tool_call_id or self.context.tool_call_id or ""
            ).strip())
        object.__setattr__(
            self, "arguments", MappingProxyType(dict(self.arguments)))


class MCPCallerAuthenticatorPort(Protocol):
    async def authenticate(
        self,
        request: MCPGatewayRequest,
    ) -> CallerIdentity: ...


@dataclass(frozen=True)
class MCPGatewayResult:
    allowed: bool
    result: object | None = None
    reason: str = ""
    audit_id: str = ""
    decision: Optional[GatewayDecision] = None
    task_handle: Optional[MCPTaskHandle] = None
    metadata: Mapping[str, object] = field(default_factory=dict)
    succeeded: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed", bool(self.allowed))
        object.__setattr__(self, "succeeded", bool(self.succeeded))
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(self, "audit_id", str(self.audit_id or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class AgentGatewayRequest:
    context: GatewayContext
    message: str
    session_id: str = ""
    agent_definition: str = ""
    route_key: str = ""
    application: Optional[ApplicationRequest] = None
    agent_contract: Optional[AgentContract] = None
    images: tuple[ImageRef, ...] = ()
    tool_allowlist: Optional[tuple[str, ...]] = None
    required_capabilities: tuple[str, ...] = ()
    environment_requirements: tuple[str, ...] = ()
    required_version_range: str = ""
    workspace_id: str = ""
    reminder_ids: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "message", str(self.message or "").strip())
        if not self.message:
            raise ValueError("AgentGatewayRequest.message 不能为空")
        object.__setattr__(
            self, "session_id", str(self.session_id or "").strip())
        object.__setattr__(
            self,
            "agent_definition",
            str(self.agent_definition or "").strip(),
        )
        object.__setattr__(
            self, "route_key", str(self.route_key or "").strip())
        object.__setattr__(self, "images", tuple(self.images or ()))
        if self.tool_allowlist is not None:
            object.__setattr__(
                self,
                "tool_allowlist",
                tuple(dict.fromkeys(
                    str(name).strip()
                    for name in self.tool_allowlist
                    if str(name).strip()
                )),
            )
        for name in (
            "required_capabilities",
            "environment_requirements",
        ):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip().casefold()
                    for item in getattr(self, name)
                    if str(item).strip()
                )),
            )
        for name in (
            "required_version_range",
            "workspace_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self,
            "reminder_ids",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.reminder_ids
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class AgentGatewayResult:
    accepted: bool
    task_id: str = ""
    business_task_id: str = ""
    runtime_execution_id: str = ""
    route: str = ""
    reason: str = ""
    handle: object | None = None
    decision: Optional[GatewayDecision] = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "accepted", bool(self.accepted))
        task_id = str(self.task_id or "").strip()
        business_task_id = str(self.business_task_id or "").strip()
        runtime_execution_id = str(
            self.runtime_execution_id or task_id).strip()
        object.__setattr__(self, "task_id", runtime_execution_id or task_id)
        object.__setattr__(self, "business_task_id", business_task_id)
        object.__setattr__(
            self, "runtime_execution_id", runtime_execution_id)
        object.__setattr__(self, "route", str(self.route or "").strip())
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


class LLMGatewayPort(Protocol):
    def route(self, request: LLMGatewayRequest) -> LLMGatewayRoute: ...


class MCPGatewayPort(Protocol):
    async def execute(self, request: MCPGatewayRequest) -> MCPGatewayResult: ...


class AgentGatewayPort(Protocol):
    async def submit(self, request: AgentGatewayRequest) -> AgentGatewayResult: ...


@dataclass(frozen=True)
class TenantQuota:
    max_concurrent: int = 2
    max_requests_per_minute: int = 60
    max_tokens_per_minute: int = 200_000
    max_cost_usd_per_task: Optional[float] = None
    guarantee: BudgetGuarantee | str = BudgetGuarantee.SOFT_BUDGET
    bounded_overage_ratio: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "max_concurrent", max(1, int(self.max_concurrent)))
        object.__setattr__(
            self,
            "max_requests_per_minute",
            max(1, int(self.max_requests_per_minute)),
        )
        object.__setattr__(
            self,
            "max_tokens_per_minute",
            max(1, int(self.max_tokens_per_minute)),
        )
        if self.max_cost_usd_per_task is not None:
            object.__setattr__(
                self,
                "max_cost_usd_per_task",
                max(0.0, float(self.max_cost_usd_per_task)),
            )
        object.__setattr__(
            self, "guarantee", BudgetGuarantee(self.guarantee))
        object.__setattr__(
            self,
            "bounded_overage_ratio",
            max(0.0, float(self.bounded_overage_ratio)),
        )


class TenantQuotaPort(Protocol):
    def reserve(
        self,
        tenant_id: str,
        *,
        tokens: int = 0,
        cost_usd: float = 0.0,
        layer: GatewayLayer | str = GatewayLayer.LLM,
        task_id: str = "",
        max_billable_tokens: int | None = None,
        max_billable_cost_usd: float | None = None,
        guarantee: BudgetGuarantee | str | None = None,
        price_version: PriceVersion | None = None,
        attribution: UsageAttribution | None = None,
    ) -> GatewayDecision: ...

    def release(
        self,
        tenant_id: str,
        *,
        layer: GatewayLayer | str = GatewayLayer.LLM,
    ) -> None: ...


@dataclass(frozen=True)
class QuotaReservation:
    reservation_id: str
    tenant_id: str
    layer: GatewayLayer
    estimated_tokens: int = 0
    estimated_cost_usd: float = 0.0
    actual_tokens: int = 0
    actual_cost_usd: float = 0.0
    status: QuotaReservationStatus | str = QuotaReservationStatus.RESERVED
    scope: QuotaReservationScope | str = QuotaReservationScope.ATTEMPT
    parent_reservation_id: str = ""
    attempt_id: str = ""
    attempt_index: int = 0
    provider: str = ""
    model: str = ""
    started_at: float = 0.0
    settled_at: float = 0.0
    max_billable_tokens: int = 0
    max_billable_cost_usd: float = 0.0
    bounded_overage_ratio: float = 0.0
    guarantee: BudgetGuarantee | str = BudgetGuarantee.SOFT_BUDGET
    guarantee_after: BudgetGuarantee | str = BudgetGuarantee.SOFT_BUDGET
    overage_tokens: int = 0
    overage_cost_usd: float = 0.0
    unknown_hold: bool = False
    scopes: tuple[BudgetScopeRef, ...] = ()
    price_version: Optional[PriceVersion] = None
    reconciliation_source: str = ""
    reconciled_at: float = 0.0
    reconciliation_variance_tokens: int = 0
    reconciliation_variance_cost_usd: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("reservation_id", "tenant_id"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.reservation_id:
            raise ValueError("QuotaReservation.reservation_id 不能为空")
        object.__setattr__(self, "layer", GatewayLayer(self.layer))
        object.__setattr__(
            self, "status", QuotaReservationStatus(self.status))
        object.__setattr__(
            self, "scope", QuotaReservationScope(self.scope))
        for name in (
            "parent_reservation_id",
            "attempt_id",
            "provider",
            "model",
            "reconciliation_source",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "attempt_index", max(0, int(self.attempt_index)))
        for name in ("estimated_tokens", "actual_tokens"):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        for name in (
            "estimated_cost_usd",
            "actual_cost_usd",
            "started_at",
            "settled_at",
            "reconciled_at",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self, "guarantee", BudgetGuarantee(self.guarantee))
        object.__setattr__(
            self,
            "guarantee_after",
            BudgetGuarantee(self.guarantee_after),
        )
        for name in (
            "max_billable_tokens",
            "overage_tokens",
            "reconciliation_variance_tokens",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        for name in (
            "max_billable_cost_usd",
            "bounded_overage_ratio",
            "overage_cost_usd",
            "reconciliation_variance_cost_usd",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self, "unknown_hold", bool(self.unknown_hold))
        object.__setattr__(self, "scopes", tuple(self.scopes))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


class ReservationQuotaPort(TenantQuotaPort, Protocol):
    def settle(
        self,
        reservation_id: str,
        *,
        tokens: int | None = None,
        cost_usd: float | None = None,
        usage_known: bool = True,
        price_version: PriceVersion | None = None,
    ) -> QuotaReservation: ...


class HierarchicalQuotaPort(
    ReservationQuotaPort, BudgetReconciliationPort, Protocol
):
    def begin_request(
        self,
        tenant_id: str,
        *,
        request_id: str,
        task_id: str = "",
        estimated_tokens: int = 0,
        estimated_cost_usd: float = 0.0,
        max_billable_tokens: int | None = None,
        max_billable_cost_usd: float | None = None,
        guarantee: BudgetGuarantee | str = BudgetGuarantee.SOFT_BUDGET,
        scopes: tuple[BudgetScopeRef, ...] = (),
        price_version: PriceVersion | None = None,
        attribution: UsageAttribution | None = None,
    ) -> QuotaReservation: ...

    def begin_attempt(
        self,
        parent_reservation_id: str,
        tenant_id: str,
        *,
        attempt_id: str,
        attempt_index: int,
        task_id: str = "",
        provider: str = "",
        model: str = "",
        estimated_tokens: int = 0,
        estimated_cost_usd: float = 0.0,
        max_billable_tokens: int | None = None,
        max_billable_cost_usd: float | None = None,
        price_version: PriceVersion | None = None,
    ) -> GatewayDecision: ...

    def settle_attempt(
        self,
        attempt_reservation_id: str,
        *,
        tokens: int | None = None,
        cost_usd: float | None = None,
        usage_known: bool = True,
        price_version: PriceVersion | None = None,
    ) -> QuotaReservation: ...

    def settle_request(
        self,
        request_reservation_id: str,
        *,
        tokens: int | None = None,
        cost_usd: float | None = None,
        usage_known: bool = True,
        price_version: PriceVersion | None = None,
    ) -> QuotaReservation: ...


@dataclass(frozen=True)
class GatewayStreamMetrics:
    correlation: GatewayCorrelation
    provider: str
    model: str
    outcome: str
    started_at: float
    first_event_at: float = 0.0
    first_token_at: float = 0.0
    finished_at: float = 0.0
    ttft_ms: float | None = None
    max_stream_idle_ms: float = 0.0
    total_duration_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    fallback_count: int = 0
    emitted_before_error: bool = False
    error_type: str = ""
    reservation_id: str = ""
    request_reservation_id: str = ""
    attempt_ids: tuple[str, ...] = ()
    request_started_at: float = 0.0
    response_headers_at: float = 0.0
    first_byte_at: float = 0.0
    first_generation_at: float = 0.0
    normal_finished_at: float = 0.0
    termination: str = ""
    retention_mode: str = ""
    content_bytes_seen: int = 0
    retained_content_bytes: int = 0
    peak_buffer_bytes: int = 0
    content_truncated: bool = False
    budget_guarantee: str = ""
    budget_guarantee_after: str = ""
    max_billable_tokens: int = 0
    max_billable_cost_usd: float = 0.0
    overage_tokens: int = 0
    overage_cost_usd: float = 0.0
    unknown_hold: bool = False

    def __post_init__(self) -> None:
        for name in (
            "provider", "model", "outcome", "error_type", "reservation_id",
            "request_reservation_id", "termination", "retention_mode",
            "budget_guarantee", "budget_guarantee_after",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        for name in (
            "started_at",
            "first_event_at",
            "first_token_at",
            "finished_at",
            "max_stream_idle_ms",
            "total_duration_ms",
            "request_started_at",
            "response_headers_at",
            "first_byte_at",
            "first_generation_at",
            "normal_finished_at",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        if self.ttft_ms is not None:
            object.__setattr__(
                self, "ttft_ms", max(0.0, float(self.ttft_ms)))
        for name in (
            "input_tokens",
            "output_tokens",
            "fallback_count",
            "content_bytes_seen",
            "retained_content_bytes",
            "peak_buffer_bytes",
            "max_billable_tokens",
            "overage_tokens",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(
            self,
            "attempt_ids",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.attempt_ids
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "content_truncated", bool(self.content_truncated))
        for name in ("max_billable_cost_usd", "overage_cost_usd"):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self, "unknown_hold", bool(self.unknown_hold))

    def to_dict(self) -> dict[str, object]:
        return {
            "correlation": self.correlation.to_dict(),
            "provider": self.provider,
            "model": self.model,
            "outcome": self.outcome,
            "started_at": self.started_at,
            "first_event_at": self.first_event_at,
            "first_token_at": self.first_token_at,
            "finished_at": self.finished_at,
            "ttft_ms": self.ttft_ms,
            "max_stream_idle_ms": self.max_stream_idle_ms,
            "total_duration_ms": self.total_duration_ms,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "fallback_count": self.fallback_count,
            "emitted_before_error": self.emitted_before_error,
            "error_type": self.error_type,
            "reservation_id": self.reservation_id,
            "request_reservation_id": self.request_reservation_id,
            "attempt_ids": list(self.attempt_ids),
            "request_started_at": self.request_started_at,
            "response_headers_at": self.response_headers_at,
            "first_byte_at": self.first_byte_at,
            "first_generation_at": self.first_generation_at,
            "normal_finished_at": self.normal_finished_at,
            "termination": self.termination,
            "retention_mode": self.retention_mode,
            "content_bytes_seen": self.content_bytes_seen,
            "retained_content_bytes": self.retained_content_bytes,
            "peak_buffer_bytes": self.peak_buffer_bytes,
            "content_truncated": self.content_truncated,
            "budget_guarantee": self.budget_guarantee,
            "budget_guarantee_after": self.budget_guarantee_after,
            "max_billable_tokens": self.max_billable_tokens,
            "max_billable_cost_usd": self.max_billable_cost_usd,
            "overage_tokens": self.overage_tokens,
            "overage_cost_usd": self.overage_cost_usd,
            "unknown_hold": self.unknown_hold,
        }


@dataclass(frozen=True)
class GatewayAttemptMetrics:
    correlation: GatewayCorrelation
    request_reservation_id: str
    attempt_id: str
    attempt_index: int
    requested_model: str
    provider: str
    model: str
    adapter_version: str
    usage_source: str
    outcome: str
    started_at: float
    finished_at: float = 0.0
    first_event_at: float = 0.0
    first_token_at: float = 0.0
    ttft_ms: float | None = None
    max_stream_idle_ms: float = 0.0
    total_duration_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    emitted: bool = False
    error_type: str = ""
    attempt_reservation_id: str = ""
    settlement_status: str = ""
    logical_model: str = ""
    logical_version: str = ""
    model_version: str = ""
    endpoint_id: str = ""
    signal_at: float = 0.0
    selection_reason: str = ""
    signal_source: str = ""
    model_selection_reason: str = ""
    routing_plan_id: str = ""
    routing_plan_version: str = ""
    route_tier: str = ""
    route_decision_id: str = ""
    route_epoch_id: str = ""
    turn_route_key: str = ""
    cache_epoch: str = ""
    task_family: str = ""
    routing_mode: str = ""
    switch_reason: str = ""
    step_id: str = ""
    call_id: str = ""
    error_kind: str = ""
    recovery_action: str = ""
    committed: bool = False
    execution_uncertain: bool = False
    attempts_remaining: int = 0
    cost_remaining_usd: Optional[float] = None
    deadline_at: Optional[float] = None
    request_started_at: float = 0.0
    response_headers_at: float = 0.0
    first_byte_at: float = 0.0
    first_generation_at: float = 0.0
    normal_finished_at: float = 0.0
    termination: str = ""
    retention_mode: str = ""
    content_bytes_seen: int = 0
    retained_content_bytes: int = 0
    audit_bytes_seen: int = 0
    retained_audit_bytes: int = 0
    peak_buffer_bytes: int = 0
    content_truncated: bool = False
    audit_truncated: bool = False
    budget_guarantee: str = ""
    budget_guarantee_after: str = ""
    max_billable_tokens: int = 0
    max_billable_cost_usd: float = 0.0
    overage_tokens: int = 0
    overage_cost_usd: float = 0.0
    unknown_hold: bool = False
    price_version: str = ""
    provider_request_id: str = ""
    upstream_http_status: int = 0
    actual_cost_usd: float = 0.0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_requested_mode: str = ""
    cache_effective_mode: str = ""
    cache_fallback: bool = False
    token_savings_usd: float = 0.0
    creation_overhead_usd: float = 0.0
    net_token_savings_usd: float = 0.0

    def __post_init__(self) -> None:
        for name in (
            "request_reservation_id",
            "attempt_id",
            "requested_model",
            "provider",
            "model",
            "adapter_version",
            "usage_source",
            "outcome",
            "error_type",
            "attempt_reservation_id",
            "settlement_status",
            "logical_model",
            "logical_version",
            "model_version",
            "endpoint_id",
            "selection_reason",
            "signal_source",
            "model_selection_reason",
            "routing_plan_id",
            "routing_plan_version",
            "route_tier",
            "route_decision_id",
            "route_epoch_id",
            "turn_route_key",
            "cache_epoch",
            "task_family",
            "routing_mode",
            "switch_reason",
            "step_id",
            "call_id",
            "error_kind",
            "recovery_action",
            "termination",
            "retention_mode",
            "budget_guarantee",
            "budget_guarantee_after",
            "price_version",
            "provider_request_id",
            "cache_requested_mode",
            "cache_effective_mode",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "attempt_index", max(0, int(self.attempt_index)))
        for name in (
            "started_at",
            "finished_at",
            "first_event_at",
            "first_token_at",
            "max_stream_idle_ms",
            "total_duration_ms",
            "signal_at",
            "request_started_at",
            "response_headers_at",
            "first_byte_at",
            "first_generation_at",
            "normal_finished_at",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        if self.ttft_ms is not None:
            object.__setattr__(
                self, "ttft_ms", max(0.0, float(self.ttft_ms)))
        for name in (
            "input_tokens",
            "output_tokens",
            "content_bytes_seen",
            "retained_content_bytes",
            "audit_bytes_seen",
            "retained_audit_bytes",
            "peak_buffer_bytes",
            "max_billable_tokens",
            "overage_tokens",
            "cache_read_tokens",
            "cache_creation_tokens",
            "upstream_http_status",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(self, "emitted", bool(self.emitted))
        object.__setattr__(self, "committed", bool(self.committed))
        object.__setattr__(
            self, "execution_uncertain",
            bool(self.execution_uncertain),
        )
        object.__setattr__(
            self, "attempts_remaining",
            max(0, int(self.attempts_remaining)),
        )
        if self.cost_remaining_usd is not None:
            object.__setattr__(
                self,
                "cost_remaining_usd",
                max(0.0, float(self.cost_remaining_usd)),
            )
        if self.deadline_at is not None:
            object.__setattr__(
                self, "deadline_at", float(self.deadline_at))
        object.__setattr__(
            self, "content_truncated", bool(self.content_truncated))
        object.__setattr__(
            self, "audit_truncated", bool(self.audit_truncated))
        for name in (
            "max_billable_cost_usd",
            "overage_cost_usd",
            "actual_cost_usd",
            "token_savings_usd",
            "creation_overhead_usd",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self,
            "net_token_savings_usd",
            float(self.net_token_savings_usd),
        )
        object.__setattr__(
            self, "unknown_hold", bool(self.unknown_hold))
        object.__setattr__(
            self, "cache_fallback", bool(self.cache_fallback))

    def to_dict(self) -> dict[str, object]:
        return {
            "correlation": self.correlation.to_dict(),
            "request_reservation_id": self.request_reservation_id,
            "attempt_id": self.attempt_id,
            "attempt_index": self.attempt_index,
            "requested_model": self.requested_model,
            "provider": self.provider,
            "model": self.model,
            "adapter_version": self.adapter_version,
            "usage_source": self.usage_source,
            "outcome": self.outcome,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "first_event_at": self.first_event_at,
            "first_token_at": self.first_token_at,
            "ttft_ms": self.ttft_ms,
            "max_stream_idle_ms": self.max_stream_idle_ms,
            "total_duration_ms": self.total_duration_ms,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "emitted": self.emitted,
            "error_type": self.error_type,
            "attempt_reservation_id": self.attempt_reservation_id,
            "settlement_status": self.settlement_status,
            "logical_model": self.logical_model,
            "logical_version": self.logical_version,
            "model_version": self.model_version,
            "endpoint_id": self.endpoint_id,
            "signal_at": self.signal_at,
            "selection_reason": self.selection_reason,
            "signal_source": self.signal_source,
            "model_selection_reason": self.model_selection_reason,
            "routing_plan_id": self.routing_plan_id,
            "routing_plan_version": self.routing_plan_version,
            "route_tier": self.route_tier,
            "route_decision_id": self.route_decision_id,
            "route_epoch_id": self.route_epoch_id,
            "turn_route_key": self.turn_route_key,
            "cache_epoch": self.cache_epoch,
            "task_family": self.task_family,
            "routing_mode": self.routing_mode,
            "switch_reason": self.switch_reason,
            "step_id": self.step_id,
            "call_id": self.call_id,
            "error_kind": self.error_kind,
            "recovery_action": self.recovery_action,
            "committed": self.committed,
            "execution_uncertain": self.execution_uncertain,
            "attempts_remaining": self.attempts_remaining,
            "cost_remaining_usd": self.cost_remaining_usd,
            "deadline_at": self.deadline_at,
            "request_started_at": self.request_started_at,
            "response_headers_at": self.response_headers_at,
            "first_byte_at": self.first_byte_at,
            "first_generation_at": self.first_generation_at,
            "normal_finished_at": self.normal_finished_at,
            "termination": self.termination,
            "retention_mode": self.retention_mode,
            "content_bytes_seen": self.content_bytes_seen,
            "retained_content_bytes": self.retained_content_bytes,
            "audit_bytes_seen": self.audit_bytes_seen,
            "retained_audit_bytes": self.retained_audit_bytes,
            "peak_buffer_bytes": self.peak_buffer_bytes,
            "content_truncated": self.content_truncated,
            "audit_truncated": self.audit_truncated,
            "budget_guarantee": self.budget_guarantee,
            "budget_guarantee_after": self.budget_guarantee_after,
            "max_billable_tokens": self.max_billable_tokens,
            "max_billable_cost_usd": self.max_billable_cost_usd,
            "overage_tokens": self.overage_tokens,
            "overage_cost_usd": self.overage_cost_usd,
            "unknown_hold": self.unknown_hold,
            "price_version": self.price_version,
            "provider_request_id": self.provider_request_id,
            "upstream_http_status": self.upstream_http_status,
            "actual_cost_usd": self.actual_cost_usd,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
            "cache_requested_mode": self.cache_requested_mode,
            "cache_effective_mode": self.cache_effective_mode,
            "cache_fallback": self.cache_fallback,
            "token_savings_usd": self.token_savings_usd,
            "creation_overhead_usd": self.creation_overhead_usd,
            "net_token_savings_usd": self.net_token_savings_usd,
        }


class GatewayMetricsPort(Protocol):
    def record_stream(self, metrics: GatewayStreamMetrics) -> None: ...

    def record_attempt(self, metrics: GatewayAttemptMetrics) -> None: ...

    def record_recovery(self, event: GatewayRecoveryEvent) -> None: ...

    def record_outcome(self, outcome: BusinessOutcome) -> None: ...

    def record_step_outcome(
        self, outcome: StepRoutingOutcome) -> None: ...


class ProviderHealthPort(Protocol):
    def is_available(self, provider: str) -> bool: ...

    def record_success(
        self,
        provider: str,
        *,
        latency_ms: float = 0.0,
    ) -> None: ...

    def record_failure(self, provider: str, error: BaseException) -> None: ...

    def routing_score(self, provider: str) -> tuple[float, float, float]: ...


class GatewayAuditPort(Protocol):
    def record(
        self,
        layer: GatewayLayer,
        context: GatewayContext,
        action: str,
        decision: GatewayDecision,
        metadata: Mapping[str, object],
        *,
        correlation: GatewayCorrelation | None = None,
    ) -> None: ...


class GatewayPorts(Protocol):
    """Cohesive access surface for the three independent gateway planes."""

    @property
    def llm(self) -> LLMGatewayPort: ...

    @property
    def mcp(self) -> MCPGatewayPort: ...

    @property
    def agent(self) -> AgentGatewayPort: ...


__all__ = [
    "AdaptiveEndpointSelectionPolicy",
    "AgentGatewayPort",
    "AgentGatewayRequest",
    "AgentGatewayResult",
    "BillingEstimate",
    "BudgetGrant",
    "BudgetGuarantee",
    "BudgetOverage",
    "BudgetReconciliationPort",
    "BudgetReconciliationRecord",
    "BudgetScopeRef",
    "EndpointRouteDecision",
    "GatewayAuditPort",
    "GatewayAttemptMetrics",
    "GatewayCorrelation",
    "GatewayContext",
    "GatewayDependencyMode",
    "GatewayDecision",
    "GatewayLayer",
    "GatewayMetricsPort",
    "GatewayPorts",
    "GatewayRecoveryEvent",
    "GatewayRecoveryEventKind",
    "GatewayStreamMetrics",
    "HierarchicalQuotaPort",
    "LLMCallBudget",
    "LLMErrorClassification",
    "LLMErrorKind",
    "LLMRecoveryAction",
    "LLMRecoveryDecision",
    "LLMGatewayPort",
    "LLMGatewayRequest",
    "LLMGatewayRoute",
    "MCPGatewayPort",
    "MCPCallerAuthenticatorPort",
    "MCPGatewayRequest",
    "MCPGatewayResult",
    "ModelAlias",
    "ModelRouteCandidate",
    "ModelRouteDecision",
    "ModelRouteRejection",
    "ModelRouteTarget",
    "ProviderHealthPort",
    "PriceVersion",
    "QuotaReservation",
    "QuotaReservationDenied",
    "QuotaReservationScope",
    "QuotaReservationStatus",
    "ReservationQuotaPort",
    "TenantQuota",
    "TenantQuotaPort",
]
