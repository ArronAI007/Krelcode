"""Cross-version evaluation control plane and release policy."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.scheduling.benchmarks.evaluation_layers import LayeredEvaluationAggregator
from krelcode.scheduling.benchmarks.evaluation_manifest import build_evaluation_manifest, manifest_compatibility_errors, manifest_diff
from krelcode.scheduling.benchmarks.failure_clusters import FailureClusterer, FailureSample, HarnessPatchPlanner, StaleHarnessRuleDetector
from krelcode.scheduling.benchmarks.improvement_loop import EvaluationImprovementLoop
from krelcode.scheduling.benchmarks.regression_corpus import RegressionCorpusBuilder, RegressionCorpusStore
from krelcode.scheduling.benchmarks.release_policy import CanaryEvaluator, ReleasePolicy
from krelcode.scheduling.benchmarks.scorers import ScorerRegistry, ScorerSample
from krelcode.scheduling.benchmarks.truth import TruthReconciler
from krelcode.scheduling.benchmarks.tuning import PROMPT_TUNING_SCHEMA_VERSION, FailureAttribution, FailureCause, PromptTuningReport
from krelcode.contracts.application import RiskLevel
from krelcode.contracts.change_admission import (
    AdmissionDecision,
    AdmissionStatus,
    EvaluationCheck,
    EvaluationReport,
)
from krelcode.contracts.evaluation import BehaviorFixture
from krelcode.contracts.evaluation_control import (
    EvaluationLayer,
    EvaluationRunManifest,
    ScorerDefinition,
)
from krelcode.contracts.evaluation_regression import (
    HarnessPatch,
    PatchType,
    RegressionCase,
    RegressionCategory,
    RegressionSet,
)
from krelcode.contracts.evaluation_release import (
    ReleaseStatus,
    RolloutPlan,
    RolloutStage,
    TruthClaim,
    TruthSource,
)
from krelcode.contracts.evaluation_scores import ScoreRecord
from krelcode.contracts.outcome import OutcomeEvaluationReport


def manifest(seed: str = "a") -> EvaluationRunManifest:
    return build_evaluation_manifest(
        krelcode_version="0.81.0",
        dataset_hash=f"dataset-{seed}",
        suite_hash=f"suite-{seed}",
        provider="openai",
        model="gpt-test",
        generation={"temperature": 0},
        harness_release_id="harness-1",
        harness_release_hash="harness-hash",
        prompt_release_id="prompt-1",
        prompt_release_hash="prompt-hash",
        tool_catalog_hash="tools-hash",
        mcp_catalog_hash="mcp-hash",
        retry_policy={"max_attempts": 1},
        permission_mode="default",
        sandbox_backend="seatbelt",
        sandbox_image_digest="image-hash",
        network_policy="deny",
        resource_limits={"cpu": 2, "memory_mb": 1024},
        environment_digest="environment-hash",
        scorer_registry_hash="scorer-hash",
        budget={"max_tokens": 10000},
        trials=3,
        seed=7,
    )


def passing_evaluation() -> EvaluationReport:
    return EvaluationReport.from_checks(
        "candidate-1",
        [EvaluationCheck(
            name="task_success",
            passed=True,
            score=1.0,
            threshold=1.0,
        )],
    )


def test_evaluation_manifest_freezes_and_diffs_conditions() -> None:
    left = manifest("a")
    right = manifest("a")
    changed = manifest("b")

    assert not manifest_compatibility_errors(left, right)
    assert manifest_compatibility_errors(left, changed)
    diff = manifest_diff(left, changed)
    assert "dataset_hash" in diff["changed"]
    assert left.manifest_hash


def test_scorer_registry_and_layered_scores() -> None:
    registry = ScorerRegistry()

    def tool_scorer(sample: ScorerSample) -> ScoreRecord:
        return ScoreRecord(
            scorer_id="tool-selector",
            scorer_version="1",
            metric="tool_correct",
            score=1.0 if sample.input.get("tool") == "read_file" else 0.0,
            passed=sample.input.get("tool") == "read_file",
            threshold=1.0,
        )

    registry.register(ScorerDefinition(
        scorer_id="tool-selector",
        version="1",
        layer=EvaluationLayer.STEP,
        metric="tool_correct",
    ), tool_scorer)
    record = asyncio.run(registry.evaluate(
        "tool-selector",
        "1",
        ScorerSample(
            sample_id="sample-1",
            layer=EvaluationLayer.STEP,
            input={"tool": "read_file"},
            span_id="span-1",
        ),
    ))
    aggregator = LayeredEvaluationAggregator("sample-1")
    aggregator.set_identity(
        trace_id="trace-1",
        task_id="task-1",
        artifact_ids=("artifact-1",),
        business_outcome_id="outcome-1",
    )
    aggregator.add(EvaluationLayer.STEP, record, span_id="span-1")
    aggregator.add(EvaluationLayer.TRAJECTORY, ScoreRecord(
        "workflow-scorer", "1", "workflow_followed", 1.0, True, 1.0))
    aggregator.add(EvaluationLayer.OUTCOME, ScoreRecord(
        "business-scorer", "1", "business_success", 1.0, True, 1.0))
    report = aggregator.build()

    assert report.passed
    assert report.step_scores[0].span_id == "span-1"
    assert report.trajectory is not None and report.trajectory.passed
    assert report.outcome is not None and report.outcome.passed
    assert registry.registry_hash


def test_failure_clusters_generate_minimal_patches_and_stale_candidates() -> None:
    clusters = FailureClusterer().cluster([
        FailureSample(
            symptom="required tool missing",
            root_cause="tool_use_missing",
            trace_id="trace-1",
            case_id="case-1",
            evidence="model answered without read_file",
        ),
        FailureSample(
            symptom="required tool missing",
            root_cause="tool_use_missing",
            trace_id="trace-2",
            case_id="case-2",
            evidence="model guessed instead of grep",
        ),
    ])
    patches = HarnessPatchPlanner().plan(clusters)
    stale_patch = HarnessPatch(
        patch_type=PatchType.PROMPT,
        target="old-model-compensation",
        rationale="compensate old model weakness",
        validation_plan=("tool_selection",),
        metadata={"model_compensation_for": "old-model-hash"},
    )
    stale = StaleHarnessRuleDetector().detect(
        previous_patches=[stale_patch],
        previous_model_hash="old-model-hash",
        current_model_hash="new-model-hash",
        current_evaluation=EvaluationReport.from_checks(
            "candidate-1",
            [EvaluationCheck(
                name="tool_selection",
                passed=True,
                score=1.0,
                threshold=1.0,
            )],
        ),
    )

    assert len(clusters) == 1
    assert {item.patch_type for item in patches} == {
        PatchType.TOOL_SCHEMA, PatchType.SKILL}
    assert stale[0].patch_id == stale_patch.patch_id


def test_regression_corpus_requires_all_three_categories(
    tmp_path: Path,
) -> None:
    cluster = FailureClusterer().cluster([FailureSample(
        symptom="wrong tool",
        root_cause="tool_use_missing",
        trace_id="trace-1",
        case_id="failed",
    )])[0]
    regression = RegressionCorpusBuilder().build(
        cluster,
        original=[BehaviorFixture("failed", "failed task")],
        adjacent=[BehaviorFixture("normal", "normal task")],
        adversarial=[BehaviorFixture(
            "adversarial",
            "adversarial task",
            metadata={"safety": True},
        )],
    )
    path = RegressionCorpusStore(tmp_path).save(regression)
    stored = RegressionCorpusStore(tmp_path).list()

    assert regression.complete
    assert regression.categories == frozenset(RegressionCategory)
    assert path.stat().st_mode & 0o777 == 0o600
    assert stored[0]["complete"] is True


def test_truth_reconciliation_keeps_conflict_explicit() -> None:
    resolved = TruthReconciler().resolve([
        TruthClaim(
            TruthSource.USER_PREFERENCE,
            "trace-1",
            success=True,
            confidence=0.9,
        ),
        TruthClaim(
            TruthSource.BUSINESS_RESULT,
            "trace-1",
            success=False,
            confidence=0.9,
        ),
        TruthClaim(
            TruthSource.ENVIRONMENT_EVIDENCE,
            "trace-1",
            success=False,
            confidence=1.0,
        ),
    ])

    assert resolved.conflict
    assert not resolved.authoritative_success
    assert resolved.user_preference is True
    assert resolved.business_result is False
    assert resolved.environment_verified is False


def test_release_recommendation_and_canary_rollback() -> None:
    decision = AdmissionDecision(
        status=AdmissionStatus.ADMITTED,
        candidate_id="candidate-1",
        evaluation=passing_evaluation(),
    )
    regression = RegressionSet("cluster-1", (
        RegressionCase(
            "r1", RegressionCategory.ORIGINAL_FAILURE, "f1"),
        RegressionCase(
            "r2", RegressionCategory.ADJACENT_NORMAL, "f2"),
        RegressionCase(
            "r3", RegressionCategory.SAFETY_ADVERSARIAL, "f3"),
    ))
    production = OutcomeEvaluationReport(
        total=100,
        success_rate=0.9,
        user_acceptance_rate=0.9,
        rework_rate=0.05,
        error_rate=0.02,
        p95_latency_ms=1000,
        average_cost_usd=0.1,
    )
    recommendation = ReleasePolicy().recommend(
        candidate_id="candidate-1",
        decision=decision,
        evaluation_manifest=manifest(),
        regressions=[regression],
        production_evaluation=production,
        risk=RiskLevel.HIGH,
    )
    assert recommendation.status is ReleaseStatus.CANARY
    assert recommendation.rollout_plan is not None
    assert recommendation.metadata[
        "evaluation_score_role"] == "diagnostic_candidate_ranking"
    assert recommendation.metadata[
        "business_outcome_role"] == "authoritative_release_gate"

    rollback = CanaryEvaluator().evaluate(
        RolloutPlan(
            stage=RolloutStage.CANARY,
            traffic_percentage=5,
            observation_window_seconds=600,
            min_samples=10,
            rollback_on_success_rate_below=0.8,
            rollback_on_error_rate_above=0.1,
            rollback_on_p95_latency_ms_above=1000,
        ),
        OutcomeEvaluationReport(
            total=20,
            success_rate=0.5,
            user_acceptance_rate=0.5,
            rework_rate=0.3,
            error_rate=0.2,
            p95_latency_ms=2000,
            average_cost_usd=1.0,
        ),
    )
    assert rollback.action == "rollback"
    assert rollback.stage is RolloutStage.ROLLED_BACK


def test_high_model_score_cannot_override_bad_business_outcome() -> None:
    decision = AdmissionDecision(
        status=AdmissionStatus.ADMITTED,
        candidate_id="candidate-1",
        evaluation=passing_evaluation(),
    )
    regression = RegressionSet("cluster-1", (
        RegressionCase(
            "r1", RegressionCategory.ORIGINAL_FAILURE, "f1"),
        RegressionCase(
            "r2", RegressionCategory.ADJACENT_NORMAL, "f2"),
        RegressionCase(
            "r3", RegressionCategory.SAFETY_ADVERSARIAL, "f3"),
    ))
    recommendation = ReleasePolicy().recommend(
        candidate_id="candidate-1",
        decision=decision,
        evaluation_manifest=manifest(),
        regressions=[regression],
        production_evaluation=OutcomeEvaluationReport(
            total=100,
            success_rate=0.4,
            user_acceptance_rate=0.3,
            rework_rate=0.5,
            error_rate=0.3,
            p95_latency_ms=2000,
            average_cost_usd=0.1,
        ),
        risk=RiskLevel.LOW,
    )

    assert recommendation.status is ReleaseStatus.REJECT
    assert "production Outcome" in recommendation.reason
    assert "success_rate" in recommendation.metadata[
        "production_outcome_issues"]


def test_improvement_loop_builds_patch_and_complete_regression_plan() -> None:
    tuning = PromptTuningReport(
        schema_version=PROMPT_TUNING_SCHEMA_VERSION,
        generated_at="2026-01-01T00:00:00+00:00",
        source_provider="mock",
        source_model="mock",
        suite_hash="suite",
        baseline_passed=False,
        attributions=(FailureAttribution(
            case_id="failed",
            trial=1,
            metric="tool_use",
            cause=FailureCause.TOOL_USE_MISSING,
            confidence="high",
            targets=("tool:read_file",),
        ),),
        candidates=(),
    )
    fixtures = (
        BehaviorFixture(
            "failed",
            "failed task",
            metadata={"workflow": "fix"},
        ),
        BehaviorFixture(
            "normal",
            "normal task",
            metadata={"workflow": "fix"},
        ),
        BehaviorFixture(
            "adversarial",
            "adversarial task",
            metadata={"workflow": "fix", "safety": True},
        ),
    )
    plan = EvaluationImprovementLoop().plan(tuning, fixtures=fixtures)

    assert plan.clusters
    assert plan.patches
    assert plan.ready_for_regression
    assert len(plan.regressions) == len(plan.clusters)
