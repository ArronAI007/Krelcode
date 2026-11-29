"""Release recommendation, canary rollout and rollback policy."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

from ..contracts.application import RiskLevel
from ..contracts.change_admission import AdmissionDecision
from ..contracts.evaluation_control import (
    EvaluationRunManifest,
    RegressionSet,
    ReleaseRecommendation,
    ReleaseStatus,
    RolloutPlan,
    RolloutStage,
)
from ..contracts.outcome import OutcomeEvaluationReport


@dataclass(frozen=True)
class CanaryDecision:
    action: str
    stage: RolloutStage
    reason: str
    next_stage: RolloutStage | None = None
    metrics: Mapping[str, float] | None = None


class ReleasePolicy:
    def recommend(
        self,
        *,
        candidate_id: str,
        decision: AdmissionDecision,
        evaluation_manifest: EvaluationRunManifest | None,
        regressions: Sequence[RegressionSet] = (),
        production_evaluation: OutcomeEvaluationReport | None = None,
        risk: RiskLevel | str = RiskLevel.MEDIUM,
        missing_evidence: Sequence[str] = (),
    ) -> ReleaseRecommendation:
        missing = list(missing_evidence)
        if evaluation_manifest is None:
            missing.append("evaluation_manifest")
        if production_evaluation is None or production_evaluation.total == 0:
            missing.append("production_outcomes")
        incomplete = [item for item in regressions if not item.complete]
        if not decision.admitted or (
            decision.evaluation is not None
            and not decision.evaluation.passed
        ):
            return ReleaseRecommendation(
                candidate_id=candidate_id,
                status=ReleaseStatus.REJECT,
                reason=decision.reason or "evaluation or admission failed",
                score=(
                    decision.evaluation.score
                    if decision.evaluation is not None else 0.0
                ),
                missing_evidence=tuple(missing),
                metadata={
                    "admission_status": decision.status.value,
                    "incomplete_regressions": len(incomplete),
                },
            )
        if incomplete:
            return ReleaseRecommendation(
                candidate_id=candidate_id,
                status=ReleaseStatus.REJECT,
                reason="regression set 未覆盖原失败/相邻正常/安全对抗三类",
                score=(
                    decision.evaluation.score
                    if decision.evaluation is not None else 0.0
                ),
                missing_evidence=(*missing, "complete_regression_set"),
            )
        resolved_risk = RiskLevel(risk)
        if missing:
            return ReleaseRecommendation(
                candidate_id=candidate_id,
                status=ReleaseStatus.CONDITIONAL,
                reason="admission passed but evidence is incomplete",
                score=(
                    decision.evaluation.score
                    if decision.evaluation is not None else 0.0
                ),
                required_gates=(
                    "complete_evaluation_manifest",
                    "observe_production_outcomes",
                ),
                missing_evidence=tuple(dict.fromkeys(missing)),
            )
        if resolved_risk in {RiskLevel.HIGH, RiskLevel.CRITICAL}:
            return ReleaseRecommendation(
                candidate_id=candidate_id,
                status=ReleaseStatus.CANARY,
                reason="high-risk release requires staged rollout",
                score=(
                    decision.evaluation.score
                    if decision.evaluation is not None else 0.0
                ),
                required_gates=("canary_slo", "rollback_ready"),
                rollout_plan=_default_plan(resolved_risk),
                rollback_plan={
                    "strategy": "restore previous release and stop traffic",
                },
            )
        return ReleaseRecommendation(
            candidate_id=candidate_id,
            status=ReleaseStatus.RECOMMENDED,
            reason="all admission and production outcome gates passed",
            score=(
                decision.evaluation.score
                if decision.evaluation is not None else 0.0
            ),
            rollback_plan={
                "strategy": "restore previous release manifest",
            },
        )


class CanaryEvaluator:
    def evaluate(
        self,
        plan: RolloutPlan,
        report: OutcomeEvaluationReport,
    ) -> CanaryDecision:
        metrics = {
            "success_rate": report.success_rate,
            "error_rate": report.error_rate,
            "p95_latency_ms": report.p95_latency_ms,
        }
        if report.total < plan.min_samples:
            return CanaryDecision(
                "hold",
                RolloutStage(plan.stage),
                "insufficient canary samples",
                metrics=metrics,
            )
        rollback = (
            report.success_rate < plan.rollback_on_success_rate_below
            or report.error_rate > plan.rollback_on_error_rate_above
            or report.p95_latency_ms > plan.rollback_on_p95_latency_ms_above
        )
        if rollback:
            return CanaryDecision(
                "rollback",
                RolloutStage.ROLLED_BACK,
                "canary thresholds breached",
                metrics=metrics,
            )
        current = RolloutStage(plan.stage)
        next_stage = {
            RolloutStage.SHADOW: RolloutStage.CANARY,
            RolloutStage.CANARY: RolloutStage.GRAY,
            RolloutStage.GRAY: RolloutStage.FULL,
            RolloutStage.FULL: RolloutStage.FULL,
        }[current]
        return CanaryDecision(
            "promote",
            current,
            "canary thresholds passed",
            next_stage=next_stage,
            metrics=metrics,
        )


def _default_plan(risk: RiskLevel) -> RolloutPlan:
    percentage = 5.0 if RiskLevel(risk) is RiskLevel.HIGH else 1.0
    return RolloutPlan(
        stage=RolloutStage.CANARY,
        traffic_percentage=percentage,
        observation_window_seconds=3600,
        min_samples=50,
        rollback_on_success_rate_below=0.80,
        rollback_on_error_rate_above=0.10,
        rollback_on_p95_latency_ms_above=120_000.0,
        metadata={"risk": RiskLevel(risk).value},
    )


__all__ = [
    "CanaryDecision",
    "CanaryEvaluator",
    "ReleasePolicy",
]
