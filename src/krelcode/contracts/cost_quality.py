"""Joint cost and coding-quality acceptance contracts."""

from __future__ import annotations

from dataclasses import dataclass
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
    metadata: Mapping[str, object] = MappingProxyType({})

    def to_dict(self) -> dict[str, object]:
        return {
            "passed": self.passed,
            "metrics": self.metrics.to_dict(),
            "checks": [item.to_dict() for item in self.checks],
            "violations": list(self.violations),
            "metadata": dict(self.metadata),
        }


def cost_quality_metrics_from_knowledge_ab(
    report: object,
    *,
    average_cost_usd: float,
    rebuild_amplification: float,
) -> CostQualityMetrics:
    return CostQualityMetrics(
        task_pass_rate=float(getattr(
            report, "knowledge_success_rate", 0.0)),
        correct_file_recall=float(getattr(
            report, "knowledge_edited_file_recall", 0.0)),
        incorrect_edit_rate=float(getattr(
            report, "knowledge_incorrect_edit_rate", 0.0)),
        average_tokens=float(getattr(
            report, "knowledge_average_tokens", 0.0)),
        p95_latency_ms=float(getattr(
            report, "knowledge_p95_latency_ms", 0.0)),
        p99_latency_ms=float(getattr(
            report, "knowledge_p99_latency_ms", 0.0)),
        average_cost_usd=max(0.0, float(average_cost_usd)),
        rebuild_amplification=max(0.0, float(rebuild_amplification)),
    )


def evaluate_cost_quality_acceptance(
    metrics: CostQualityMetrics,
    policy: CostQualityPolicy | None = None,
) -> CostQualityAcceptanceReport:
    selected = policy or CostQualityPolicy()
    definitions = (
        (
            "task-pass-rate",
            "task_pass_rate",
            metrics.task_pass_rate,
            selected.minimum_task_pass_rate,
            "min",
        ),
        (
            "correct-file-recall",
            "correct_file_recall",
            metrics.correct_file_recall,
            selected.minimum_correct_file_recall,
            "min",
        ),
        (
            "incorrect-edit-rate",
            "incorrect_edit_rate",
            metrics.incorrect_edit_rate,
            selected.maximum_incorrect_edit_rate,
            "max",
        ),
        (
            "average-tokens",
            "average_tokens",
            metrics.average_tokens,
            selected.maximum_average_tokens,
            "max",
        ),
        (
            "p95-latency",
            "p95_latency_ms",
            metrics.p95_latency_ms,
            selected.maximum_p95_latency_ms,
            "max",
        ),
        (
            "p99-latency",
            "p99_latency_ms",
            metrics.p99_latency_ms,
            selected.maximum_p99_latency_ms,
            "max",
        ),
        (
            "average-cost",
            "average_cost_usd",
            metrics.average_cost_usd,
            selected.maximum_average_cost_usd,
            "max",
        ),
        (
            "rebuild-amplification",
            "rebuild_amplification",
            metrics.rebuild_amplification,
            selected.maximum_rebuild_amplification,
            "max",
        ),
    )
    checks = tuple(
        CostQualityCheck(
            check_id=check_id,
            metric=metric,
            observed=observed,
            threshold=threshold,
            comparator=comparator,
            status=(
                CostQualityCheckStatus.PASSED
                if (
                    observed >= threshold
                    if comparator == "min"
                    else observed <= threshold
                )
                else CostQualityCheckStatus.FAILED
            ),
        )
        for check_id, metric, observed, threshold, comparator in definitions
    )
    violations = tuple(
        item.check_id for item in checks
        if item.status is CostQualityCheckStatus.FAILED
    )
    return CostQualityAcceptanceReport(
        passed=not violations,
        metrics=metrics,
        checks=checks,
        violations=violations,
    )


__all__ = [
    "CostQualityAcceptanceReport",
    "CostQualityCheck",
    "CostQualityCheckStatus",
    "CostQualityMetrics",
    "CostQualityPolicy",
    "cost_quality_metrics_from_knowledge_ab",
    "evaluate_cost_quality_acceptance",
]
