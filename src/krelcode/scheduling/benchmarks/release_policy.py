"""Release recommendation, canary rollout and rollback policy."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

from krelcode.contracts.application import RiskLevel
from krelcode.contracts.change_admission import AdmissionDecision
from krelcode.contracts.evaluation_control import EvaluationRunManifest
from krelcode.contracts.evaluation_regression import RegressionSet
from krelcode.contracts.evaluation_release import (
    ReleaseRecommendation,
    ReleaseStatus,
    RolloutPlan,
    RolloutStage,
)
from krelcode.contracts.outcome import OutcomeEvaluationReport
from krelcode.observability.metrics import SLOThresholds


@dataclass(frozen=True)
class CanaryDecision:
    action: str
    stage: RolloutStage
    reason: str
    next_stage: RolloutStage | None = None
    metrics: Mapping[str, float] | None = None


class ReleasePolicy:
    def __init__(self, slo_thresholds: SLOThresholds | None = None) -> None:
        self.slo_thresholds = slo_thresholds or SLOThresholds()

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
        authority = _authority_metadata(
            production_evaluation,
            base={
                "admission_status": decision.status.value,
                "incomplete_regressions": len(incomplete),
            },
        )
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
                metadata=authority,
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
                metadata=authority,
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
                metadata=authority,
            )
        outcome_issues = _production_outcome_issues(
            production_evaluation, self.slo_thresholds)
        if outcome_issues:
            return ReleaseRecommendation(
                candidate_id=candidate_id,
                status=ReleaseStatus.REJECT,
                reason=(
                    "production Outcome 未达到发布门槛: "
                    + ", ".join(outcome_issues)),
                score=(
                    decision.evaluation.score
                    if decision.evaluation is not None else 0.0
                ),
                metadata={
                    **authority,
                    "production_outcome_issues": outcome_issues,
                },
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
                rollout_plan=_default_plan(
                    resolved_risk, self.slo_thresholds),
                rollback_plan={
                    "strategy": "restore previous release and stop traffic",
                },
                metadata=authority,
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
            metadata=authority,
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


def _default_plan(
    risk: RiskLevel,
    thresholds: SLOThresholds,
) -> RolloutPlan:
    percentage = 5.0 if RiskLevel(risk) is RiskLevel.HIGH else 1.0
    return RolloutPlan(
        stage=RolloutStage.CANARY,
        traffic_percentage=percentage,
        observation_window_seconds=3600,
        min_samples=max(1, max(50, int(thresholds.min_samples))),
        rollback_on_success_rate_below=thresholds.min_success_rate,
        rollback_on_error_rate_above=thresholds.max_error_rate,
        rollback_on_p95_latency_ms_above=thresholds.max_p95_latency_ms,
        metadata={"risk": RiskLevel(risk).value},
    )


def _authority_metadata(
    production: OutcomeEvaluationReport | None,
    *,
    base: Mapping[str, object],
) -> dict[str, object]:
    return {
        **dict(base),
        "evaluation_score_role": "diagnostic_candidate_ranking",
        "business_outcome_role": "authoritative_release_gate",
        "business_outcome_observed": bool(
            production is not None and production.total > 0),
        "release_from_evaluation_score_alone": False,
    }


def _production_outcome_issues(
    production: OutcomeEvaluationReport | None,
    thresholds: SLOThresholds,
) -> tuple[str, ...]:
    if production is None or production.total <= 0:
        return ()
    issues: list[str] = []
    if production.success_rate < thresholds.min_success_rate:
        issues.append("success_rate")
    if production.user_acceptance_rate < thresholds.min_user_acceptance_rate:
        issues.append("user_acceptance_rate")
    if production.rework_rate > thresholds.max_rework_rate:
        issues.append("rework_rate")
    if production.error_rate > thresholds.max_error_rate:
        issues.append("error_rate")
    if production.p95_latency_ms > thresholds.max_p95_latency_ms:
        issues.append("p95_latency_ms")
    if production.average_cost_usd > thresholds.max_average_cost_usd:
        issues.append("average_cost_usd")
    return tuple(issues)


__all__ = [
    "CanaryDecision",
    "CanaryEvaluator",
    "ReleasePolicy",
]
