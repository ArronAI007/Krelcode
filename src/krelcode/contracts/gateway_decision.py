"""Gateway verdicts and quota reservations.

Split out of ``contracts.gateway``: the decision value and the quota reservation it
may deny are read together, and neither depends on request or metric shapes."""

from __future__ import annotations

from .budget import BudgetGuarantee, BudgetScopeRef, PriceVersion
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional

__all__ = [
    "GatewayDecision",
    "GatewayDependencyMode",
    "GatewayLayer",
    "QuotaReservation",
    "QuotaReservationDenied",
    "QuotaReservationScope",
    "QuotaReservationStatus",
    "TenantQuota",
]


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
