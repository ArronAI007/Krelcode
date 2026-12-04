"""Joint cost and coding-quality acceptance contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping


class CostQualityCheckStatus(str, Enum):
    PASSED = "passed"
    FAILED = "failed"


@dataclass(frozen=True)
class CostQualityMetrics:
    task_pass_rate: float
    correct_file_recall: float
    incorrect_edit_rate: float
    average_tokens: float
    p95_latency_ms: float
    p99_latency_ms: float
    average_cost_usd: float
    rebuild_amplification: float

    def __post_init__(self) -> None:
        for name in (
            "task_pass_rate",
            "correct_file_recall",
            "incorrect_edit_rate",
        ):
            object.__setattr__(
                self,
                name,
                min(1.0, max(0.0, float(getattr(self, name)))),
            )
        for name in (
            "average_tokens",
            "p95_latency_ms",
            "p99_latency_ms",
            "average_cost_usd",
            "rebuild_amplification",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        if self.p99_latency_ms < self.p95_latency_ms:
            object.__setattr__(
                self,
                "p99_latency_ms",
                self.p95_latency_ms,
            )

    def to_dict(self) -> dict[str, float]:
        return {
            "task_pass_rate": self.task_pass_rate,
            "correct_file_recall": self.correct_file_recall,
            "incorrect_edit_rate": self.incorrect_edit_rate,
            "average_tokens": self.average_tokens,
            "p95_latency_ms": self.p95_latency_ms,
            "p99_latency_ms": self.p99_latency_ms,
            "average_cost_usd": self.average_cost_usd,
            "rebuild_amplification": self.rebuild_amplification,
        }


@dataclass(frozen=True)
class CostQualityPolicy:
    minimum_task_pass_rate: float = 0.9
    minimum_correct_file_recall: float = 0.9
    maximum_incorrect_edit_rate: float = 0.05
    maximum_average_tokens: float = 120_000.0
    maximum_p95_latency_ms: float = 120_000.0
    maximum_p99_latency_ms: float = 240_000.0
    maximum_average_cost_usd: float = 5.0
    maximum_rebuild_amplification: float = 2.0

    def __post_init__(self) -> None:
        for name in (
            "minimum_task_pass_rate",
            "minimum_correct_file_recall",
            "maximum_incorrect_edit_rate",
        ):
            object.__setattr__(
                self,
                name,
                min(1.0, max(0.0, float(getattr(self, name)))),
            )
        for name in (
            "maximum_average_tokens",
            "maximum_p95_latency_ms",
            "maximum_p99_latency_ms",
            "maximum_average_cost_usd",
            "maximum_rebuild_amplification",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))


@dataclass(frozen=True)
class CostQualityCheck:
    check_id: str
    metric: str
    observed: float
    threshold: float
    comparator: str
    status: CostQualityCheckStatus | str

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "status",
            CostQualityCheckStatus(self.status),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "check_id": self.check_id,
            "metric": self.metric,
            "observed": self.observed,
            "threshold": self.threshold,
            "comparator": self.comparator,
            "status": CostQualityCheckStatus(self.status).value,
        }


@dataclass(frozen=True)
class CostQualityAcceptanceReport:
    passed: bool
    metrics: CostQualityMetrics
    checks: tuple[CostQualityCheck, ...]
    violations: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(
        default_factory=lambda: MappingProxyType({}))

    def to_dict(self) -> dict[str, object]:
        return {
            "passed": self.passed,
            "metrics": self.metrics.to_dict(),
            "checks": [item.to_dict() for item in self.checks],
            "violations": list(self.violations),
            "metadata": dict(self.metadata),
        }






__all__ = [
    "CostQualityAcceptanceReport",
    "CostQualityCheck",
    "CostQualityCheckStatus",
    "CostQualityMetrics",
    "CostQualityPolicy",
]
