"""Derivations over ``cost_quality`` contracts."""

from __future__ import annotations

from .cost_quality import CostQualityAcceptanceReport, CostQualityCheck, CostQualityCheckStatus, CostQualityMetrics, CostQualityPolicy

__all__ = [
    "cost_quality_metrics_from_knowledge_ab",
    "evaluate_cost_quality_acceptance",
]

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
