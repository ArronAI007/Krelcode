"""Gateway and quota port protocols."""

from __future__ import annotations

from typing import Mapping, Protocol
from .attribution import UsageAttribution
from .budget import BudgetGuarantee, BudgetReconciliationPort, BudgetScopeRef, PriceVersion
from .gateway_routing_policy import StepRoutingOutcome
from .outcome import BusinessOutcome
from .gateway_reliability import GatewayRecoveryEvent
from .mcp_context import CallerIdentity

from krelcode.contracts.gateway_decision import GatewayDecision, GatewayLayer, QuotaReservation
from krelcode.contracts.gateway_metrics import GatewayAttemptMetrics, GatewayStreamMetrics
from krelcode.contracts.gateway_request import (
    AgentGatewayRequest,
    AgentGatewayResult,
    GatewayContext,
    GatewayCorrelation,
    LLMGatewayRequest,
    LLMGatewayRoute,
    MCPGatewayRequest,
    MCPGatewayResult,
)


class MCPCallerAuthenticatorPort(Protocol):
    async def authenticate(
        self,
        request: MCPGatewayRequest,
    ) -> CallerIdentity: ...


class LLMGatewayPort(Protocol):
    def route(self, request: LLMGatewayRequest) -> LLMGatewayRoute: ...


class MCPGatewayPort(Protocol):
    async def execute(self, request: MCPGatewayRequest) -> MCPGatewayResult: ...


class AgentGatewayPort(Protocol):
    async def submit(self, request: AgentGatewayRequest) -> AgentGatewayResult: ...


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
