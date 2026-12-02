"""Unified task budget usage, thresholds and unfinished manifests."""

from __future__ import annotations

import time
import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Protocol

from .attribution import UsageAttribution


class BudgetGuarantee(str, Enum):
    RATE_LIMIT = "rate_limit"
    SOFT_BUDGET = "soft_budget"
    BOUNDED_HARD_BUDGET = "bounded_hard_budget"
    STRICT_BUDGET = "strict_budget"


class BudgetScopeKind(str, Enum):
    ORGANIZATION = "organization"
    PROJECT = "project"
    TASK = "task"
    REQUEST = "request"
    ATTEMPT = "attempt"


@dataclass(frozen=True)
class BudgetScopeRef:
    kind: BudgetScopeKind | str
    scope_id: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", BudgetScopeKind(self.kind))
        object.__setattr__(
            self, "scope_id", str(self.scope_id or "").strip())
        if not self.scope_id:
            raise ValueError("BudgetScopeRef.scope_id 不能为空")

    @property
    def key(self) -> str:
        return f"{BudgetScopeKind(self.kind).value}:{self.scope_id}"


@dataclass(frozen=True)
class BudgetGrant:
    scope: BudgetScopeRef
    max_tokens: int
    max_cost_usd: float
    guarantee: BudgetGuarantee | str = BudgetGuarantee.STRICT_BUDGET

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "guarantee", BudgetGuarantee(self.guarantee))
        object.__setattr__(
            self, "max_tokens", max(0, int(self.max_tokens)))
        object.__setattr__(
            self, "max_cost_usd", max(0.0, float(self.max_cost_usd)))


@dataclass(frozen=True)
class BudgetPressureSignal:
    dimension: str
    remaining_ratio: float
    estimated_exhaustion_seconds: Optional[float] = None
    source: str = "gateway"
    attribution: UsageAttribution = field(default_factory=UsageAttribution)
    guarantee: BudgetGuarantee | str = BudgetGuarantee.SOFT_BUDGET
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "dimension", str(self.dimension or "").strip())
        if not self.dimension:
            raise ValueError("BudgetPressureSignal.dimension 不能为空")
        object.__setattr__(
            self,
            "remaining_ratio",
            min(1.0, max(0.0, float(self.remaining_ratio))),
        )
        if self.estimated_exhaustion_seconds is not None:
            object.__setattr__(
                self,
                "estimated_exhaustion_seconds",
                max(0.0, float(self.estimated_exhaustion_seconds)),
            )
        object.__setattr__(
            self, "source", str(self.source or "gateway").strip())
        object.__setattr__(
            self, "guarantee", BudgetGuarantee(self.guarantee))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "dimension": self.dimension,
            "remaining_ratio": self.remaining_ratio,
            "estimated_exhaustion_seconds": (
                self.estimated_exhaustion_seconds),
            "source": self.source,
            "attribution": self.attribution.to_dict(),
            "guarantee": BudgetGuarantee(self.guarantee).value,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class BudgetOverage:
    reservation_id: str
    tokens: int = 0
    cost_usd: float = 0.0
    guaranteed: BudgetGuarantee | str = BudgetGuarantee.STRICT_BUDGET
    downgraded_to: BudgetGuarantee | str = (
        BudgetGuarantee.BOUNDED_HARD_BUDGET)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "reservation_id",
            str(self.reservation_id or "").strip())
        object.__setattr__(self, "tokens", max(0, int(self.tokens)))
        object.__setattr__(
            self, "cost_usd", max(0.0, float(self.cost_usd)))
        object.__setattr__(
            self, "guaranteed", BudgetGuarantee(self.guaranteed))
        object.__setattr__(
            self, "downgraded_to",
            BudgetGuarantee(self.downgraded_to))

    @property
    def detected(self) -> bool:
        return self.tokens > 0 or self.cost_usd > 0


@dataclass(frozen=True)
class PriceVersion:
    catalog_id: str
    version: str
    model: str
    input_per_million: float
    output_per_million: float
    cache_read_factor: float
    cache_creation_factor: float
    effective_at: float = 0.0
    source_digest: str = ""

    def __post_init__(self) -> None:
        for name in (
            "catalog_id", "version", "model", "source_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.catalog_id or not self.version or not self.model:
            raise ValueError("PriceVersion 缺少 catalog/version/model")
        for name in (
            "input_per_million",
            "output_per_million",
            "cache_read_factor",
            "cache_creation_factor",
            "effective_at",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))


@dataclass(frozen=True)
class BillingEstimate:
    max_billable_tokens: int
    max_billable_cost_usd: float
    price_version: Optional[PriceVersion] = None
    input_tokens: int = 0
    max_output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "max_billable_tokens",
            max(0, int(self.max_billable_tokens)),
        )
        object.__setattr__(
            self,
            "max_billable_cost_usd",
            max(0.0, float(self.max_billable_cost_usd)),
        )
        for name in (
            "input_tokens",
            "max_output_tokens",
            "cache_read_tokens",
            "cache_creation_tokens",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))


@dataclass(frozen=True)
class BudgetReconciliationRecord:
    reservation_id: str
    actual_tokens: int
    actual_cost_usd: float
    usage_known: bool = True
    source: str = "provider"
    record_id: str = ""
    price_version: Optional[PriceVersion] = None
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    observed_at: float = 0.0

    def __post_init__(self) -> None:
        for name in ("reservation_id", "source", "record_id"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.reservation_id:
            raise ValueError(
                "BudgetReconciliationRecord.reservation_id 不能为空")
        if not self.source:
            raise ValueError(
                "BudgetReconciliationRecord.source 不能为空")
        object.__setattr__(
            self, "actual_tokens", max(0, int(self.actual_tokens)))
        object.__setattr__(
            self,
            "actual_cost_usd",
            max(0.0, float(self.actual_cost_usd)),
        )
        for name in (
            "cache_read_tokens",
            "cache_creation_tokens",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(
            self, "observed_at", max(0.0, float(self.observed_at)))

    @property
    def fingerprint(self) -> str:
        if self.record_id:
            return self.record_id
        payload = {
            "reservation_id": self.reservation_id,
            "source": self.source,
            "actual_tokens": self.actual_tokens,
            "actual_cost_usd": round(self.actual_cost_usd, 12),
            "usage_known": self.usage_known,
            "price_version": (
                self.price_version.version
                if self.price_version is not None else ""
            ),
            "observed_at": self.observed_at,
        }
        return hashlib.sha256(
            json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()


class BudgetReconciliationPort(Protocol):
    def reconcile(
        self,
        record: BudgetReconciliationRecord,
    ) -> object: ...


class BudgetDimension(str, Enum):
    STEPS = "steps"
    TOKENS = "tokens"
    COST_USD = "cost_usd"
    TOOL_CALLS = "tool_calls"
    SUBAGENTS = "subagents"
    HIGH_RISK_ACTIONS = "high_risk_actions"
    ELAPSED_SECONDS = "elapsed_seconds"


class BudgetLevel(str, Enum):
    NORMAL = "normal"
    SOFT_LIMIT = "soft_limit"
    HARD_LIMIT = "hard_limit"


class BudgetAction(str, Enum):
    CONTINUE = "continue"
    CONVERGE = "converge"
    ASK_USER = "ask_user"
    EXTEND = "extend"
    PARTIAL_DELIVERY = "partial_delivery"
    STOP = "stop"


@dataclass(frozen=True)
class BudgetLimit:
    soft: Optional[float] = None
    hard: Optional[float] = None

    def as_record(self) -> dict[str, object]:
        return {"soft": self.soft, "hard": self.hard}


@dataclass(frozen=True)
class BudgetDimensionState:
    dimension: BudgetDimension | str
    used: float
    soft_limit: Optional[float]
    hard_limit: Optional[float]
    level: BudgetLevel | str
    remaining: Optional[float]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "dimension", BudgetDimension(self.dimension))
        object.__setattr__(self, "level", BudgetLevel(self.level))
        object.__setattr__(self, "used", max(0.0, float(self.used)))
        if self.soft_limit is not None:
            object.__setattr__(
                self, "soft_limit", max(0.0, float(self.soft_limit)))
        if self.hard_limit is not None:
            object.__setattr__(
                self, "hard_limit", max(0.0, float(self.hard_limit)))
        if self.remaining is not None:
            object.__setattr__(
                self, "remaining", max(0.0, float(self.remaining)))

    def as_record(self) -> dict[str, object]:
        return {
            "dimension": BudgetDimension(self.dimension).value,
            "used": self.used,
            "soft_limit": self.soft_limit,
            "hard_limit": self.hard_limit,
            "level": BudgetLevel(self.level).value,
            "remaining": self.remaining,
        }


@dataclass(frozen=True)
class BudgetSnapshot:
    action: BudgetAction | str
    dimensions: tuple[BudgetDimensionState, ...] = ()
    soft_dimensions: tuple[str, ...] = ()
    hard_dimensions: tuple[str, ...] = ()
    convergence_mode: bool = False
    delegation_blocked: bool = False
    extensions_used: int = 0
    guarantee: BudgetGuarantee | str = BudgetGuarantee.SOFT_BUDGET
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(self, "action", BudgetAction(self.action))
        object.__setattr__(self, "dimensions", tuple(self.dimensions))
        object.__setattr__(
            self,
            "soft_dimensions",
            tuple(dict.fromkeys(
                str(item) for item in self.soft_dimensions if str(item))),
        )
        object.__setattr__(
            self,
            "hard_dimensions",
            tuple(dict.fromkeys(
                str(item) for item in self.hard_dimensions if str(item))),
        )
        object.__setattr__(
            self, "extensions_used", max(0, int(self.extensions_used)))
        object.__setattr__(
            self, "guarantee", BudgetGuarantee(self.guarantee))

    @property
    def exhausted(self) -> bool:
        return BudgetAction(self.action) in {
            BudgetAction.PARTIAL_DELIVERY,
            BudgetAction.STOP,
        }

    def as_record(self) -> dict[str, object]:
        return {
            "action": BudgetAction(self.action).value,
            "dimensions": [
                item.as_record() for item in self.dimensions
            ],
            "soft_dimensions": list(self.soft_dimensions),
            "hard_dimensions": list(self.hard_dimensions),
            "convergence_mode": self.convergence_mode,
            "delegation_blocked": self.delegation_blocked,
            "extensions_used": self.extensions_used,
            "guarantee": BudgetGuarantee(self.guarantee).value,
            "created_at": self.created_at,
        }

    def pressure_signals(
        self,
        *,
        attribution: UsageAttribution | None = None,
        source: str = "harness",
    ) -> tuple[BudgetPressureSignal, ...]:
        selected = attribution or UsageAttribution()
        output: list[BudgetPressureSignal] = []
        for item in self.dimensions:
            hard = item.hard_limit
            ratio = (
                (item.remaining or 0.0) / hard
                if hard and hard > 0 else 1.0
            )
            output.append(BudgetPressureSignal(
                dimension=BudgetDimension(item.dimension).value,
                remaining_ratio=ratio,
                estimated_exhaustion_seconds=(
                    item.remaining
                    if BudgetDimension(item.dimension)
                    is BudgetDimension.ELAPSED_SECONDS else None
                ),
                source=source,
                attribution=selected,
                guarantee=self.guarantee,
                metadata={"level": BudgetLevel(item.level).value},
            ))
        return tuple(output)


@dataclass(frozen=True)
class UnfinishedItem:
    kind: str
    id: str
    summary: str
    status: str = "pending"
    reason: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("kind", "id", "summary", "status", "reason"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.summary:
            raise ValueError("UnfinishedItem.summary 不能为空")
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def as_record(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "id": self.id,
            "summary": self.summary,
            "status": self.status,
            "reason": self.reason,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class UnfinishedManifest:
    goal: str
    reason: str
    items: tuple[UnfinishedItem, ...] = ()
    completed: tuple[str, ...] = ()
    partial_deliverables: tuple[str, ...] = ()
    next_steps: tuple[str, ...] = ()
    budget: Optional[BudgetSnapshot] = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("goal", "reason"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "items", tuple(self.items))
        for name in ("completed", "partial_deliverables", "next_steps"):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip()
                    for item in getattr(self, name)
                    if str(item).strip()
                )),
            )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def as_record(self) -> dict[str, object]:
        return {
            "goal": self.goal,
            "reason": self.reason,
            "items": [item.as_record() for item in self.items],
            "completed": list(self.completed),
            "partial_deliverables": list(self.partial_deliverables),
            "next_steps": list(self.next_steps),
            "budget": (
                self.budget.as_record() if self.budget is not None else None),
            "metadata": dict(self.metadata),
        }


__all__ = [
    "BudgetAction",
    "BudgetDimension",
    "BudgetDimensionState",
    "BudgetLevel",
    "BudgetLimit",
    "BudgetGrant",
    "BudgetGuarantee",
    "BudgetOverage",
    "BudgetReconciliationPort",
    "BudgetReconciliationRecord",
    "BudgetScopeKind",
    "BudgetScopeRef",
    "BudgetSnapshot",
    "BillingEstimate",
    "PriceVersion",
    "UnfinishedItem",
    "UnfinishedManifest",
]
