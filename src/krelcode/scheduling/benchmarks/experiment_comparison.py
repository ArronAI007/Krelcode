"""Compare controlled evaluation arms without collapsing validity gates."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping, Sequence, cast

from .behavior_models import BehaviorReport
from krelcode.contracts.rollout import RolloutStatus


@dataclass(frozen=True)
class ExperimentArmMetrics:
    arm: str
    trials: int
    valid_trials: int
    valid_rollout_rate: float
    pass_rate: float
    environment_failure_rate: float
    provider_failure_rate: float
    average_model_latency_ms: float
    average_ttft_ms: float
    average_cost_usd: float | None
    valid_rollouts_per_second: float
    metadata: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "arm": self.arm,
            "trials": self.trials,
            "valid_trials": self.valid_trials,
            "valid_rollout_rate": self.valid_rollout_rate,
            "pass_rate": self.pass_rate,
            "environment_failure_rate": self.environment_failure_rate,
            "provider_failure_rate": self.provider_failure_rate,
            "average_model_latency_ms": self.average_model_latency_ms,
            "average_ttft_ms": self.average_ttft_ms,
            "average_cost_usd": self.average_cost_usd,
            "valid_rollouts_per_second": (
                self.valid_rollouts_per_second),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ExperimentComparison:
    baseline_arm: str
    ablation_dimension: str
    paired_cases: tuple[str, ...]
    arms: tuple[ExperimentArmMetrics, ...]
    deltas: Mapping[str, Mapping[str, float]]

    def to_dict(self) -> dict[str, object]:
        return {
            "baseline_arm": self.baseline_arm,
            "ablation_dimension": self.ablation_dimension,
            "paired_cases": list(self.paired_cases),
            "arms": [item.to_dict() for item in self.arms],
            "deltas": {
                arm: dict(values)
                for arm, values in self.deltas.items()
            },
        }


class ExperimentComparator:
    def compare(
        self,
        reports: Sequence[BehaviorReport],
        *,
        baseline_arm: str,
    ) -> ExperimentComparison:
        if len(reports) < 2:
            raise ValueError("A/B 比较至少需要两个实验臂")
        arms = tuple(
            str(report.profile.get("experiment_arm", "") or "")
            for report in reports
        )
        if any(not arm for arm in arms):
            raise ValueError("A/B report 缺少 experiment_arm")
        if len(set(arms)) != len(arms):
            raise ValueError("同一实验臂不能重复提供多份 report")
        if baseline_arm not in arms:
            raise ValueError(f"未知 baseline arm: {baseline_arm}")
        implementation_hashes = {
            str(report.profile.get("evaluation_implementation_hash", "") or "")
            for report in reports
        }
        if len(implementation_hashes) != 1:
            raise ValueError(
                "A/B 比较要求相同 evaluation_implementation_hash")
        dimensions = {
            str(report.profile.get("ablation_dimension", "") or "")
            for report in reports
        }
        if len(dimensions) != 1 or "" in dimensions:
            raise ValueError("A/B report 缺少一致的 ablation_dimension")
        case_sets = {
            tuple(sorted({item.case_id for item in report.results}))
            for report in reports
        }
        if len(case_sets) != 1:
            raise ValueError("A/B 比较要求相同 paired cases")
        paired_cases = next(iter(case_sets))
        metrics = tuple(
            _arm_metrics(arm, report)
            for arm, report in zip(arms, reports)
        )
        baseline = next(
            item for item in metrics if item.arm == baseline_arm)
        deltas = {
            item.arm: {
                "pass_rate": item.pass_rate - baseline.pass_rate,
                "valid_rollout_rate": (
                    item.valid_rollout_rate - baseline.valid_rollout_rate),
                "environment_failure_rate": (
                    item.environment_failure_rate
                    - baseline.environment_failure_rate),
                "provider_failure_rate": (
                    item.provider_failure_rate
                    - baseline.provider_failure_rate),
                "average_model_latency_ms": (
                    item.average_model_latency_ms
                    - baseline.average_model_latency_ms),
                "average_ttft_ms": (
                    item.average_ttft_ms - baseline.average_ttft_ms),
                "valid_rollouts_per_second": (
                    item.valid_rollouts_per_second
                    - baseline.valid_rollouts_per_second),
            }
            for item in metrics
        }
        return ExperimentComparison(
            baseline_arm=baseline_arm,
            ablation_dimension=next(iter(dimensions)),
            paired_cases=paired_cases,
            arms=metrics,
            deltas=deltas,
        )


def _arm_metrics(arm: str, report: BehaviorReport) -> ExperimentArmMetrics:
    summary = cast(Mapping[str, object], report.as_dict()["summary"])
    model_latencies = [
        float(str(item.get("latency_ms_total", 0) or 0))
        for item in (
            result.model_execution for result in report.results
            if result.valid_for_evaluation
        )
    ]
    model_ttft = [
        float(str(item.get("ttft_ms_total", 0) or 0))
        for item in (
            result.model_execution for result in report.results
            if result.valid_for_evaluation
        )
    ]
    costs = [
        float(result.cost_usd) for result in report.results
        if result.cost_usd is not None and result.valid_for_evaluation
    ]
    return ExperimentArmMetrics(
        arm=arm,
        trials=int(str(summary.get("trials", 0) or 0)),
        valid_trials=int(str(summary.get("valid_trials", 0) or 0)),
        valid_rollout_rate=float(str(
            summary.get("valid_rollout_rate", 0.0) or 0.0)),
        pass_rate=float(str(summary.get("pass_rate", 0.0) or 0.0)),
        environment_failure_rate=float(str(
            summary.get("environment_failure_rate", 0.0) or 0.0)),
        provider_failure_rate=(
            sum(
                1 for result in report.results
                if RolloutStatus(result.status)
                is RolloutStatus.PROVIDER_FAILED
            ) / max(1, len(report.results))
        ),
        average_model_latency_ms=_average(model_latencies),
        average_ttft_ms=_average(model_ttft),
        average_cost_usd=(
            round(sum(costs) / len(costs), 6) if costs else None),
        valid_rollouts_per_second=float(
            str(summary.get("effective_valid_rollouts_per_second", 0.0)
                or 0.0)),
        metadata={"profile": dict(report.profile)},
    )


def _average(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


__all__ = [
    "ExperimentArmMetrics",
    "ExperimentComparator",
    "ExperimentComparison",
]
