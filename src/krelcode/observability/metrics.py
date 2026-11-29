"""Production SLO evaluation and alerting over outcome cohorts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

from ..contracts.outcome import OutcomeEvaluationReport


@dataclass(frozen=True)
class SLOThresholds:
    min_samples: int = 1
    min_success_rate: float = 0.8
    min_user_acceptance_rate: float = 0.7
    max_rework_rate: float = 0.2
    max_error_rate: float = 0.1
    max_p95_latency_ms: float = 120_000.0
    max_average_cost_usd: float = 5.0


@dataclass(frozen=True)
class SLOAlert:
    code: str
    severity: str
    metric: str
    current: float
    threshold: float
    message: str

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "severity": self.severity,
            "metric": self.metric,
            "current": self.current,
            "threshold": self.threshold,
            "message": self.message,
        }


@dataclass(frozen=True)
class SLOSnapshot:
    total: int
    thresholds: SLOThresholds
    outcome_evaluation: OutcomeEvaluationReport
    alerts: tuple[SLOAlert, ...] = ()

    @property
    def healthy(self) -> bool:
        return not any(
            alert.severity in {"error", "critical"} for alert in self.alerts)

    def to_dict(self) -> dict[str, object]:
        return {
            "healthy": self.healthy,
            "total": self.total,
            "thresholds": {
                key: getattr(self.thresholds, key)
                for key in (
                    "min_samples",
                    "min_success_rate",
                    "min_user_acceptance_rate",
                    "max_rework_rate",
                    "max_error_rate",
                    "max_p95_latency_ms",
                    "max_average_cost_usd",
                )
            },
            "metrics": self.outcome_evaluation.to_dict(),
            "alerts": [item.to_dict() for item in self.alerts],
        }


class SLOMonitor:
    def __init__(self, thresholds: SLOThresholds | None = None) -> None:
        self.thresholds = thresholds or SLOThresholds()

    def evaluate(
        self,
        report: OutcomeEvaluationReport,
    ) -> SLOSnapshot:
        thresholds = self.thresholds
        alerts: list[SLOAlert] = []
        if report.total < thresholds.min_samples:
            alerts.append(SLOAlert(
                "insufficient_samples",
                "warning",
                "sample_size",
                float(report.total),
                float(thresholds.min_samples),
                "生产 Outcome 样本不足，SLO 结论不具统计意义",
            ))
        self._minimum(
            alerts, "success_rate", report.success_rate,
            thresholds.min_success_rate)
        self._minimum(
            alerts, "user_acceptance_rate", report.user_acceptance_rate,
            thresholds.min_user_acceptance_rate)
        self._maximum(
            alerts, "rework_rate", report.rework_rate,
            thresholds.max_rework_rate, "error")
        self._maximum(
            alerts, "error_rate", report.error_rate,
            thresholds.max_error_rate, "critical")
        self._maximum(
            alerts, "p95_latency_ms", report.p95_latency_ms,
            thresholds.max_p95_latency_ms, "warning")
        self._maximum(
            alerts, "average_cost_usd", report.average_cost_usd,
            thresholds.max_average_cost_usd, "warning")
        return SLOSnapshot(
            total=report.total,
            thresholds=thresholds,
            outcome_evaluation=report,
            alerts=tuple(alerts),
        )

    @staticmethod
    def _minimum(
        alerts: list[SLOAlert],
        metric: str,
        current: float,
        threshold: float,
        severity: str = "error",
    ) -> None:
        if current >= threshold:
            return
        alerts.append(SLOAlert(
            f"slo_{metric}_below",
            severity,
            metric,
            current,
            threshold,
            f"{metric} {current:g} 低于阈值 {threshold:g}",
        ))

    @staticmethod
    def _maximum(
        alerts: list[SLOAlert],
        metric: str,
        current: float,
        threshold: float,
        severity: str,
    ) -> None:
        if current <= threshold:
            return
        alerts.append(SLOAlert(
            f"slo_{metric}_exceeded",
            severity,
            metric,
            current,
            threshold,
            f"{metric} {current:g} 超过阈值 {threshold:g}",
        ))


def thresholds_from_mapping(
    raw: Mapping[str, object],
) -> SLOThresholds:
    defaults = SLOThresholds()
    return SLOThresholds(
        min_samples=_int(raw.get("min_samples"), defaults.min_samples),
        min_success_rate=_float(
            raw.get("min_success_rate"), defaults.min_success_rate),
        min_user_acceptance_rate=_float(
            raw.get("min_user_acceptance_rate"),
            defaults.min_user_acceptance_rate,
        ),
        max_rework_rate=_float(
            raw.get("max_rework_rate"), defaults.max_rework_rate),
        max_error_rate=_float(
            raw.get("max_error_rate"), defaults.max_error_rate),
        max_p95_latency_ms=_float(
            raw.get("max_p95_latency_ms"), defaults.max_p95_latency_ms),
        max_average_cost_usd=_float(
            raw.get("max_average_cost_usd"), defaults.max_average_cost_usd),
    )


def _int(value: object, default: int) -> int:
    try:
        return int(str(value)) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _float(value: object, default: float) -> float:
    try:
        return float(str(value)) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


__all__ = [
    "SLOAlert",
    "SLOMonitor",
    "SLOSnapshot",
    "SLOThresholds",
    "thresholds_from_mapping",
]
