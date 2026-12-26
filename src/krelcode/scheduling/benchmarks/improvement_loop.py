"""Explicit Trace -> Cluster -> Patch -> Regression -> Release loop."""

from __future__ import annotations

from typing import Sequence

from krelcode.contracts.application import RiskLevel
from krelcode.contracts.change_admission import AdmissionDecision
from krelcode.contracts.evaluation import BehaviorFixture
from krelcode.contracts.evaluation_control import EvaluationRunManifest
from krelcode.contracts.evaluation_regression import EvaluationImprovementPlan, RegressionSet
from krelcode.contracts.evaluation_release import ReleaseRecommendation
from krelcode.contracts.outcome import OutcomeEvaluationReport
from .failure_clusters import FailureClusterer, HarnessPatchPlanner
from .regression_corpus import RegressionCorpusBuilder
from .release_policy import ReleasePolicy
from .tuning import PromptTuningReport


class EvaluationImprovementLoop:
    def __init__(self) -> None:
        self.clusterer = FailureClusterer()
        self.patch_planner = HarnessPatchPlanner()
        self.regression_builder = RegressionCorpusBuilder()
        self.release_policy = ReleasePolicy()

    def plan(
        self,
        tuning: PromptTuningReport,
        *,
        fixtures: Sequence[BehaviorFixture],
        metadata: dict[str, object] | None = None,
    ) -> EvaluationImprovementPlan:
        clusters = self.clusterer.from_tuning_report(tuning)
        patches = self.patch_planner.plan(clusters)
        regressions: list[RegressionSet] = []
        for cluster in clusters:
            try:
                regressions.append(
                    self.regression_builder.build_from_pool(
                        cluster, fixtures))
            except ValueError:
                regressions.append(RegressionSet(
                    cluster.cluster_id, ()))
        return EvaluationImprovementPlan(
            source="benchmark_failure_trajectories",
            clusters=clusters,
            patches=patches,
            regressions=tuple(regressions),
            metadata=metadata or {},
        )

    def recommend_release(
        self,
        *,
        candidate_id: str,
        admission: AdmissionDecision,
        manifest: EvaluationRunManifest,
        plan: EvaluationImprovementPlan,
        production: OutcomeEvaluationReport,
        risk: RiskLevel | str = RiskLevel.MEDIUM,
        missing_evidence: Sequence[str] = (),
    ) -> ReleaseRecommendation:
        return self.release_policy.recommend(
            candidate_id=candidate_id,
            decision=admission,
            evaluation_manifest=manifest,
            regressions=plan.regressions,
            production_evaluation=production,
            risk=risk,
            missing_evidence=missing_evidence,
        )


__all__ = ["EvaluationImprovementLoop"]
