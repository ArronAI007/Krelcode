"""Explicit Trace -> Cluster -> Patch -> Regression -> Release loop."""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Mapping, Optional, Sequence

from krelcode.contracts.application import RiskLevel
from krelcode.contracts.change_admission import (
    AdmissionDecision,
    AdmissionStatus,
    ChangeApproval,
    ChangeCandidate,
    ChangeType,
    EvaluationReport,
    RollbackManifest,
)
from krelcode.contracts.evaluation import BehaviorFixture
from krelcode.contracts.evaluation_control import EvaluationRunManifest
from krelcode.contracts.evaluation_regression import (
    EvaluationImprovementPlan,
    FailureCluster,
    HarnessPatch,
    PatchType,
    RegressionSet,
)
from krelcode.contracts.evaluation_release import ReleaseRecommendation
from krelcode.contracts.outcome import (
    BusinessOutcome,
    OutcomeEvaluationReport,
    OutcomeStatus,
)
from krelcode.decision.governance.change_pipeline import DefaultAdmissionGate
from krelcode.decision.governance.control_plane.helpers import governance_for_change
from .failure_clusters import (
    FailureClusterer,
    FailureSample,
    HarnessPatchPlanner,
)
from .ports import BenchmarkPorts, evaluate_and_admit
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




@dataclass(frozen=True)
class SelfImprovementExperience:
    """Content-light experience record produced by one reflection cycle."""

    experience_id: str
    source: str
    status: str
    clusters: tuple[Mapping[str, object], ...] = ()
    patches: tuple[Mapping[str, object], ...] = ()
    candidate_id: str = ""
    admission_status: str = ""
    admission_reason: str = ""
    evaluation_passed: Optional[bool] = None
    evaluation_score: float = 0.0
    requires_human: bool = False
    errors: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "clusters",
            tuple(MappingProxyType(dict(item)) for item in self.clusters))
        object.__setattr__(
            self, "patches",
            tuple(MappingProxyType(dict(item)) for item in self.patches))
        object.__setattr__(
            self, "errors", tuple(str(item) for item in self.errors))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "experience_id": self.experience_id,
            "source": self.source,
            "status": self.status,
            "clusters": [dict(item) for item in self.clusters],
            "patches": [dict(item) for item in self.patches],
            "candidate_id": self.candidate_id,
            "admission_status": self.admission_status,
            "admission_reason": self.admission_reason,
            "evaluation_passed": self.evaluation_passed,
            "evaluation_score": self.evaluation_score,
            "requires_human": self.requires_human,
            "errors": list(self.errors),
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class SelfImprovementCycleReport:
    cycle_id: str
    experience: SelfImprovementExperience
    plan: Optional[EvaluationImprovementPlan] = None
    candidate: Optional[ChangeCandidate] = None
    evaluation: Optional[EvaluationReport] = None
    admission: Optional[AdmissionDecision] = None
    status: str = "no_signal"
    errors: tuple[str, ...] = ()

    @property
    def ready_for_release(self) -> bool:
        return (
            self.admission is not None
            and AdmissionStatus(self.admission.status) is AdmissionStatus.ADMITTED
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "cycle_id": self.cycle_id,
            "status": self.status,
            "ready_for_release": self.ready_for_release,
            "experience": self.experience.to_dict(),
            "candidate_id": (
                self.candidate.candidate_id if self.candidate else ""),
            "evaluation": (
                {
                    "passed": self.evaluation.passed,
                    "score": self.evaluation.score,
                    "checks": [
                        {"name": item.name, "passed": item.passed}
                        for item in self.evaluation.checks
                    ],
                }
                if self.evaluation is not None else None
            ),
            "admission": (
                {
                    "status": AdmissionStatus(self.admission.status).value,
                    "reason": self.admission.reason,
                    "release_recommendation": dict(
                        self.admission.release_recommendation or {}),
                }
                if self.admission is not None else None
            ),
            "errors": list(self.errors),
        }


class SelfImprovementLoop(EvaluationImprovementLoop):
    """Autonomous reflection -> patch -> evaluation -> admission loop.

    Production failures/Outcomes/benchmark attribution are reflected into
    clusters and patches, a candidate change is built, evaluated through the
    injected benchmark harness, and passed through the existing governance
    admission gate.  The loop never hot-applies a candidate: admitted changes
    remain release candidates subject to the release/canary policy and rollback
    manifest.  When no evaluator is configured it fails visible as
    ``awaiting_evaluation`` instead of pretending to learn.
    """

    def __init__(
        self,
        *,
        ports: Optional[BenchmarkPorts] = None,
        gate: Optional[DefaultAdmissionGate] = None,
        release_policy: Optional[ReleasePolicy] = None,
        experience_path: Optional[Path] = None,
        reflection_sink: Optional[Callable[[SelfImprovementCycleReport], object]] = None,
    ) -> None:
        super().__init__()
        self.ports = ports
        self.gate = gate or DefaultAdmissionGate()
        if release_policy is not None:
            self.release_policy = release_policy
        self.experience_path = (
            Path(experience_path) if experience_path is not None else None)
        self.reflection_sink = reflection_sink

    def reflect_clusters(
        self,
        *,
        tuning: Optional[PromptTuningReport] = None,
        failures: Sequence[FailureSample] = (),
        outcomes: Sequence[BusinessOutcome] = (),
    ) -> tuple[FailureCluster, ...]:
        if tuning is not None:
            return self.clusterer.from_tuning_report(tuning)
        samples = list(failures)
        for outcome in outcomes:
            if (
                OutcomeStatus(outcome.status) is OutcomeStatus.SUCCESS
                and (
                    outcome.user_feedback is None
                    or outcome.user_feedback.accepted
                )
            ):
                continue
            symptom = str(
                (outcome.metadata.get("error_kind") or "")
                or OutcomeStatus(outcome.status).value)
            root_cause = (
                "runtime_error"
                if OutcomeStatus(outcome.status)
                in {OutcomeStatus.FAILED, OutcomeStatus.PENDING}
                else "task_quality"
            )
            samples.append(FailureSample(
                symptom=symptom,
                root_cause=root_cause,
                trace_id=outcome.trace_id,
                case_id=outcome.task_id,
                evidence=OutcomeStatus(outcome.status).value,
                confidence=0.8,
                metadata={
                    "outcome_id": outcome.outcome_id,
                    "model": outcome.model,
                    "release": outcome.agent_release_id,
                },
            ))
        return self.clusterer.cluster(samples) if samples else ()

    def build_plan(
        self,
        clusters: Sequence[FailureCluster],
        *,
        fixtures: Sequence[BehaviorFixture],
        source: str = "self_improvement",
    ) -> Optional[EvaluationImprovementPlan]:
        if not clusters:
            return None
        patches = self.patch_planner.plan(clusters)
        regressions: list[RegressionSet] = []
        for cluster in clusters:
            try:
                regressions.append(
                    self.regression_builder.build_from_pool(
                        cluster, fixtures))
            except ValueError:
                regressions.append(RegressionSet(cluster.cluster_id, ()))
        return EvaluationImprovementPlan(
            source=source,
            clusters=tuple(clusters),
            patches=patches,
            regressions=tuple(regressions),
            metadata={"reflection": "autonomous"},
        )

    def candidate_from_plan(
        self,
        plan: EvaluationImprovementPlan,
        *,
        before: Optional[Mapping[str, object]] = None,
    ) -> Optional[ChangeCandidate]:
        if not plan.patches:
            return None
        patch: HarnessPatch = plan.patches[0]
        change_type = _change_type_for_patch(patch.patch_type)
        return ChangeCandidate(
            change_type=change_type,
            target=patch.target,
            before=dict(before or {"revision": "current"}),
            after={
                "patch_id": patch.patch_id,
                "patch_type": PatchType(patch.patch_type).value,
                "target": patch.target,
                "rationale": patch.rationale,
                "validation_plan": list(patch.validation_plan),
                "rollback_plan": dict(patch.rollback_plan),
            },
            risk=RiskLevel(patch.risk),
            evidence=(),
            metadata={
                "source": plan.source,
                "plan_id": plan.plan_id,
                "cluster_ids": [item.cluster_id for item in plan.clusters],
                "patch_ids": [item.patch_id for item in plan.patches],
                "autonomous_candidate": True,
            },
        )

    async def run_cycle(
        self,
        *,
        candidate: Optional[ChangeCandidate] = None,
        fixtures: Sequence[BehaviorFixture] = (),
        tuning: Optional[PromptTuningReport] = None,
        failures: Sequence[FailureSample] = (),
        outcomes: Sequence[BusinessOutcome] = (),
        evaluation: Optional[EvaluationReport] = None,
        evaluation_manifest: Optional[EvaluationRunManifest] = None,
        production_outcome_report: Optional[OutcomeEvaluationReport] = None,
        approval: Optional[ChangeApproval] = None,
        rollback: Optional[RollbackManifest] = None,
        tool_context: object = None,
        fixture_ids: tuple[str, ...] = (),
        max_concurrency: int = 1,
        source: str = "self_improvement",
        metadata: Optional[Mapping[str, object]] = None,
    ) -> SelfImprovementCycleReport:
        cycle_id = f"cycle-{uuid.uuid4().hex[:12]}"
        errors: list[str] = []
        clusters = self.reflect_clusters(
            tuning=tuning, failures=failures, outcomes=outcomes)
        plan = self.build_plan(clusters, fixtures=fixtures, source=source)
        if candidate is None and plan is not None:
            candidate = self.candidate_from_plan(plan)
        status = "no_signal"
        admission: Optional[AdmissionDecision] = None
        evaluated: Optional[EvaluationReport] = evaluation
        requires_human = False
        if clusters and candidate is not None:
            if plan is not None:
                candidate = _with_plan_metadata(candidate, plan)
            if self.ports is not None:
                selected_ids = fixture_ids or tuple(
                    case.fixture_id
                    for regression in (plan.regressions if plan else ())
                    for case in regression.cases
                )
                try:
                    admission = await evaluate_and_admit(
                        self.ports,
                        self.gate,
                        candidate,
                        fixture_ids=selected_ids,
                        approval=approval,
                        rollback=rollback,
                        governance_decision=governance_for_change(
                            candidate,
                            tool_context=tool_context,  # type: ignore[arg-type]
                        ),
                        production_evaluation=evaluation,
                        evaluation_manifest=evaluation_manifest,
                        regressions=plan.regressions if plan else (),
                        production_outcome_report=production_outcome_report,
                        release_policy=self.release_policy,
                        max_concurrency=max_concurrency,
                    )
                    evaluated = admission.evaluation or evaluated
                    status = AdmissionStatus(admission.status).value
                    requires_human = status != "admitted"
                except Exception as exc:
                    errors.append(f"evaluate_and_admit: {type(exc).__name__}: {exc}")
                    status = "evaluation_failed"
                    requires_human = True
            elif evaluation is not None:
                admission = self.gate.admit(
                    candidate,
                    evaluation=evaluation,
                    approval=approval,
                    rollback=rollback,
                    governance_decision=governance_for_change(
                        candidate,
                        tool_context=tool_context,  # type: ignore[arg-type]
                    ),
                )
                status = AdmissionStatus(admission.status).value
                requires_human = status != "admitted"
            else:
                status = "awaiting_evaluation"
                errors.append("未配置评测器，候选变更进入待评测队列")
        elif not clusters:
            status = "no_signal"
        else:
            status = "needs_patch"
        experience = SelfImprovementExperience(
            experience_id=f"exp-{uuid.uuid4().hex[:12]}",
            source=source,
            status=status,
            clusters=tuple(
                item.to_dict() for item in clusters),
            patches=tuple(
                _patch_record(item) for item in (plan.patches if plan else ())),
            candidate_id=(
                candidate.candidate_id if candidate is not None else ""),
            admission_status=(
                AdmissionStatus(admission.status).value
                if admission is not None else ""),
            admission_reason=(
                admission.reason if admission is not None else ""),
            evaluation_passed=(
                evaluated.passed if evaluated is not None else None),
            evaluation_score=(
                evaluated.score if evaluated is not None else 0.0),
            requires_human=requires_human,
            errors=tuple(errors),
            metadata={
                **dict(metadata or {}),
                "cycle_id": cycle_id,
            },
        )
        report = SelfImprovementCycleReport(
            cycle_id=cycle_id,
            experience=experience,
            plan=plan,
            candidate=candidate,
            evaluation=evaluated,
            admission=admission,
            status=status,
            errors=tuple(errors),
        )
        self._persist_experience(experience)
        if self.reflection_sink is not None:
            try:
                self.reflection_sink(report)
            except Exception as exc:
                errors.append(f"reflection_sink: {type(exc).__name__}: {exc}")
                report = SelfImprovementCycleReport(
                    cycle_id=cycle_id,
                    experience=SelfImprovementExperience(
                        experience_id=experience.experience_id,
                        source=source,
                        status=status,
                        clusters=experience.clusters,
                        patches=experience.patches,
                        candidate_id=experience.candidate_id,
                        admission_status=experience.admission_status,
                        admission_reason=experience.admission_reason,
                        evaluation_passed=experience.evaluation_passed,
                        evaluation_score=experience.evaluation_score,
                        requires_human=requires_human,
                        errors=tuple(errors),
                        metadata=experience.metadata,
                    ),
                    plan=plan,
                    candidate=candidate,
                    evaluation=evaluated,
                    admission=admission,
                    status=status,
                    errors=tuple(errors),
                )
        return report

    def _persist_experience(self, experience: SelfImprovementExperience) -> None:
        if self.experience_path is None:
            return
        path = Path(self.experience_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(
                experience.to_dict(),
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ) + "\n")


def _change_type_for_patch(patch_type: PatchType | str) -> ChangeType:
    kind = PatchType(patch_type)
    if kind is PatchType.CONTEXT:
        return ChangeType.CONTEXT_POLICY
    if kind is PatchType.SKILL:
        return ChangeType.SKILL
    if kind is PatchType.MEMORY:
        return ChangeType.MEMORY
    if kind is PatchType.KNOWLEDGE:
        return ChangeType.KNOWLEDGE
    if kind is PatchType.TOOL_SCHEMA:
        return ChangeType.TOOL_CATALOG
    if kind is PatchType.MODEL_ROUTE:
        return ChangeType.GATEWAY_ROUTE_POLICY
    return ChangeType.PROMPT


def _with_plan_metadata(
    candidate: ChangeCandidate,
    plan: EvaluationImprovementPlan,
) -> ChangeCandidate:
    return ChangeCandidate(
        change_type=candidate.change_type,
        target=candidate.target,
        before=candidate.before,
        after=candidate.after,
        risk=candidate.risk,
        affected_artifacts=candidate.affected_artifacts,
        evidence=candidate.evidence,
        candidate_id=candidate.candidate_id,
        created_at=candidate.created_at,
        expires_at=candidate.expires_at,
        asset_id=candidate.asset_id,
        asset_scope=candidate.asset_scope,
        project_id=candidate.project_id,
        metadata={
            **dict(candidate.metadata),
            "improvement_plan_id": plan.plan_id,
            "cluster_ids": [item.cluster_id for item in plan.clusters],
            "patch_ids": [item.patch_id for item in plan.patches],
        },
    )


def _patch_record(patch: HarnessPatch) -> dict[str, object]:
    return {
        "patch_id": patch.patch_id,
        "patch_type": PatchType(patch.patch_type).value,
        "target": patch.target,
        "rationale": patch.rationale,
        "risk": RiskLevel(patch.risk).value,
        "affected_clusters": list(patch.affected_clusters),
        "validation_plan": list(patch.validation_plan),
        "rollback_plan": dict(patch.rollback_plan),
    }


__all__ = [
    "EvaluationImprovementLoop",
    "SelfImprovementCycleReport",
    "SelfImprovementExperience",
    "SelfImprovementLoop",
]
