"""Gateway requests, contexts and results across layers.

Split out of ``contracts.gateway``; depends on ``gateway_decision`` for the verdict
shapes, never the other way round."""

from __future__ import annotations

from ..core.messages import ImageRef
from .agent import AgentContract
from .application import ApplicationRequest, TaskBudget
from .attribution import UsageAttribution, stable_project_id
from .budget import BillingEstimate, BudgetGuarantee, BudgetScopeRef
from .gateway_reliability import LLMCallBudget
from .gateway_routing import ModelRouteDecision
from .mcp_context import CallerIdentity, MCPProtocolContext
from .mcp_task import MCPTaskHandle
from .principal import VerifiedPrincipal
from .trace import TraceContext
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Optional

from .gateway_decision import GatewayDecision, GatewayLayer

__all__ = [
    "AgentGatewayRequest",
    "AgentGatewayResult",
    "GatewayContext",
    "GatewayCorrelation",
    "LLMGatewayRequest",
    "LLMGatewayRoute",
    "MCPGatewayRequest",
    "MCPGatewayResult",
]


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
