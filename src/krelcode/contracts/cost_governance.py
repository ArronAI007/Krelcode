"""Cost attribution contracts for storage, indexing and model usage."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Sequence

from .attribution import AttributionStatus, UsageAttribution


class CostCategory(str, Enum):
    STORAGE = "storage"
    INDEX = "index"
    MODEL = "model"


@dataclass(frozen=True)
class CostDimensions:
    principal_id: str = ""
    project_id: str = ""
    workspace_id: str = ""
    agent_id: str = ""
    workload_id: str = ""
    task_id: str = ""
    task_type: str = ""
    business_task_id: str = ""
    runtime_execution_id: str = ""
    attribution_status: AttributionStatus | str = (
        AttributionStatus.UNATTRIBUTED)

    def __post_init__(self) -> None:
        for name in (
            
            "principal_id",
            
            "project_id",
            "workspace_id",
            "agent_id",
            "workload_id",
            "task_id",
            "task_type",
            "business_task_id",
            "runtime_execution_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        business_task_id = self.business_task_id or self.task_id
        if business_task_id:
            object.__setattr__(self, "business_task_id", business_task_id)
            object.__setattr__(self, "task_id", business_task_id)
        object.__setattr__(
            self,
            "attribution_status",
            AttributionStatus(
                AttributionStatus.ATTRIBUTED
                if business_task_id else self.attribution_status),
        )

    def key(
        self,
        group_by: Sequence[str],
    ) -> tuple[str, ...]:
        values: list[str] = []
        for name in group_by:
            value = getattr(self, name) or ""
            if name == "attribution_status":
                values.append(AttributionStatus(value).value)
            else:
                values.append(str(value))
        return tuple(values)

    def to_dict(self) -> dict[str, str]:
        return {
            "principal_id": self.principal_id,
            "project_id": self.project_id,
            "workspace_id": self.workspace_id,
            "agent_id": self.agent_id,
            "workload_id": self.workload_id,
            "task_id": self.task_id,
            "task_type": self.task_type,
            "business_task_id": self.business_task_id,
            "runtime_execution_id": self.runtime_execution_id,
            "attribution_status": AttributionStatus(
                self.attribution_status).value,
        }

    @classmethod
    def from_attribution(
        cls,
        attribution: UsageAttribution,
    ) -> "CostDimensions":
        return cls(
            principal_id=attribution.principal_id,
            project_id=attribution.project_id,
            workspace_id=attribution.workspace_id,
            agent_id=attribution.agent_id,
            workload_id=attribution.workload_id,
            task_id=attribution.task_id,
            task_type=attribution.task_type,
            business_task_id=attribution.business_task_id,
            runtime_execution_id=attribution.runtime_execution_id,
            attribution_status=attribution.attribution_status,
        )


@dataclass(frozen=True)
class CostLedgerEntry:
    category: CostCategory | str
    dimensions: CostDimensions = field(default_factory=CostDimensions)
    amount_usd: float = 0.0
    bytes: int = 0
    tokens: int = 0
    rebuild_bytes: int = 0
    rebuild_items: int = 0
    at: float = field(default_factory=time.time)
    source_system: str = ""
    object_id: str = ""
    entry_id: str = ""
    attempt_id: str = ""
    call_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "category", CostCategory(self.category))
        for name in (
            "source_system", "object_id", "entry_id", "attempt_id", "call_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self,
            "entry_id",
            self.entry_id or f"cost-{uuid.uuid4().hex[:16]}",
        )
        for name in (
            "bytes",
            "tokens",
            "rebuild_bytes",
            "rebuild_items",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(
            self, "amount_usd", max(0.0, float(self.amount_usd)))
        object.__setattr__(
            self, "at", max(0.0, float(self.at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def rebuild_amplification(self) -> float:
        if self.rebuild_bytes <= 0:
            return 0.0
        return round(
            self.rebuild_bytes / max(1, self.bytes), 4)

    def to_dict(self) -> dict[str, object]:
        return {
            "entry_id": self.entry_id,
            "category": CostCategory(self.category).value,
            "dimensions": self.dimensions.to_dict(),
            "amount_usd": self.amount_usd,
            "bytes": self.bytes,
            "tokens": self.tokens,
            "rebuild_bytes": self.rebuild_bytes,
            "rebuild_items": self.rebuild_items,
            "at": self.at,
            "source_system": self.source_system,
            "object_id": self.object_id,
            "attempt_id": self.attempt_id,
            "call_id": self.call_id,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "CostLedgerEntry":
        dimensions = raw.get("dimensions")
        metadata = raw.get("metadata")
        return cls(
            entry_id=str(raw.get("entry_id") or ""),
            category=str(raw.get("category") or "storage"),
            dimensions=CostDimensions(
                **(
                    {
                        key: str(value or "")
                        for key, value in dimensions.items()
                    }
                    if isinstance(dimensions, Mapping) else {}
                )
            ),
            amount_usd=float(str(raw.get("amount_usd") or 0.0)),
            bytes=int(str(raw.get("bytes") or 0)),
            tokens=int(str(raw.get("tokens") or 0)),
            rebuild_bytes=int(str(raw.get("rebuild_bytes") or 0)),
            rebuild_items=int(str(raw.get("rebuild_items") or 0)),
            at=float(str(raw.get("at") or 0.0)),
            source_system=str(raw.get("source_system") or ""),
            object_id=str(raw.get("object_id") or ""),
            attempt_id=str(raw.get("attempt_id") or ""),
            call_id=str(raw.get("call_id") or ""),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}
            ),
        )


@dataclass(frozen=True)
class CostAggregate:
    dimensions: CostDimensions
    event_count: int = 0
    storage_cost_usd: float = 0.0
    index_cost_usd: float = 0.0
    model_cost_usd: float = 0.0
    bytes: int = 0
    tokens: int = 0
    index_source_bytes: int = 0
    rebuild_bytes: int = 0
    rebuild_items: int = 0

    @property
    def total_cost_usd(self) -> float:
        return round(
            self.storage_cost_usd
            + self.index_cost_usd
            + self.model_cost_usd,
            8,
        )

    @property
    def rebuild_amplification(self) -> float:
        return round(
            self.rebuild_bytes / max(1, self.index_source_bytes), 4)

    def to_dict(self) -> dict[str, object]:
        return {
            **self.dimensions.to_dict(),
            "event_count": self.event_count,
            "storage_cost_usd": self.storage_cost_usd,
            "index_cost_usd": self.index_cost_usd,
            "model_cost_usd": self.model_cost_usd,
            "total_cost_usd": self.total_cost_usd,
            "bytes": self.bytes,
            "tokens": self.tokens,
            "index_source_bytes": self.index_source_bytes,
            "rebuild_bytes": self.rebuild_bytes,
            "rebuild_items": self.rebuild_items,
            "rebuild_amplification": self.rebuild_amplification,
        }


@dataclass(frozen=True)
class CostRollupReport:
    generated_at: float
    group_by: tuple[str, ...]
    aggregates: tuple[CostAggregate, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "generated_at", max(0.0, float(self.generated_at)))
        object.__setattr__(self, "group_by", tuple(self.group_by))

    @property
    def total_cost_usd(self) -> float:
        return round(sum(
            item.total_cost_usd for item in self.aggregates), 8)

    @property
    def bytes(self) -> int:
        return sum(item.bytes for item in self.aggregates)

    @property
    def tokens(self) -> int:
        return sum(item.tokens for item in self.aggregates)

    def to_dict(self) -> dict[str, object]:
        return {
            "generated_at": self.generated_at,
            "group_by": list(self.group_by),
            "total_cost_usd": self.total_cost_usd,
            "bytes": self.bytes,
            "tokens": self.tokens,
            "aggregates": [
                item.to_dict() for item in self.aggregates
            ],
        }


@dataclass(frozen=True)
class TokenUsageRecord:
    timestamp: float
    task_id: str = ""
    agent_id: str = ""
    task_type: str = ""
    provider: str = ""
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    usage_known: bool = True

    def __post_init__(self) -> None:
        for name in (
            "task_id", "agent_id", "task_type", "provider", "model",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        for name in (
            "input_tokens", "output_tokens", "cache_read_tokens",
            "cache_creation_tokens", "total_tokens",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name) or 0)))
        computed = self.input_tokens + self.output_tokens
        object.__setattr__(
            self, "total_tokens", max(self.total_tokens, computed))
        object.__setattr__(
            self, "cost_usd", max(0.0, float(self.cost_usd or 0.0)))
        object.__setattr__(
            self, "timestamp", max(0.0, float(self.timestamp or 0.0)))
        object.__setattr__(self, "usage_known", bool(self.usage_known))

    def to_dict(self) -> dict[str, object]:
        return {
            "timestamp": self.timestamp,
            "task_id": self.task_id,
            "agent_id": self.agent_id,
            "task_type": self.task_type,
            "provider": self.provider,
            "model": self.model,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
            "total_tokens": self.total_tokens,
            "cost_usd": self.cost_usd,
            "usage_known": self.usage_known,
        }


@dataclass(frozen=True)
class TokenUsageBucket:
    dimension: str
    key: str
    attempts: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    budget_tokens: int = 0
    utilization: float | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "dimension": self.dimension,
            "key": self.key,
            "attempts": self.attempts,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
            "total_tokens": self.total_tokens,
            "cost_usd": self.cost_usd,
            "budget_tokens": self.budget_tokens,
            "utilization": self.utilization,
        }


@dataclass(frozen=True)
class TokenWindowUsage:
    name: str
    seconds: float
    attempts: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    budget_tokens: int = 0
    utilization: float | None = None
    status: str = "untracked"

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "seconds": self.seconds,
            "attempts": self.attempts,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
            "total_tokens": self.total_tokens,
            "cost_usd": self.cost_usd,
            "budget_tokens": self.budget_tokens,
            "utilization": self.utilization,
            "status": self.status,
        }


@dataclass(frozen=True)
class TokenBudgetAlert:
    code: str
    severity: str
    scope: str
    key: str
    message: str
    current: float
    threshold: float
    ratio: float = 0.0
    window_seconds: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "severity": self.severity,
            "scope": self.scope,
            "key": self.key,
            "message": self.message,
            "current": self.current,
            "threshold": self.threshold,
            "ratio": self.ratio,
            "window_seconds": self.window_seconds,
        }


@dataclass(frozen=True)
class TokenBudgetReport:
    generated_at: float
    total_tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cost_usd: float = 0.0
    attempts: int = 0
    windows: tuple[TokenWindowUsage, ...] = ()
    tasks: tuple[TokenUsageBucket, ...] = ()
    agents: tuple[TokenUsageBucket, ...] = ()
    alerts: tuple[TokenBudgetAlert, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    @property
    def healthy(self) -> bool:
        return not any(
            alert.severity in {"error", "critical"} for alert in self.alerts)

    def to_dict(self) -> dict[str, object]:
        return {
            "generated_at": self.generated_at,
            "healthy": self.healthy,
            "total_tokens": self.total_tokens,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
            "cost_usd": self.cost_usd,
            "attempts": self.attempts,
            "windows": [item.to_dict() for item in self.windows],
            "tasks": [item.to_dict() for item in self.tasks],
            "agents": [item.to_dict() for item in self.agents],
            "alerts": [item.to_dict() for item in self.alerts],
            "metadata": dict(self.metadata),
        }


__all__ = [
    "CostAggregate",
    "CostCategory",
    "CostDimensions",
    "CostLedgerEntry",
    "CostRollupReport",
    "TokenBudgetAlert",
    "TokenBudgetReport",
    "TokenUsageBucket",
    "TokenUsageRecord",
    "TokenWindowUsage",
]
