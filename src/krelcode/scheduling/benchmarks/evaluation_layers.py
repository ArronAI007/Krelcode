"""Step, trajectory and outcome score aggregation."""

from __future__ import annotations

from dataclasses import replace
from typing import Mapping

from krelcode.contracts.application import RiskLevel
from krelcode.contracts.change_admission import EvaluationCheck, EvaluationReport
from krelcode.contracts.evaluation_control import EvaluationLayer
from krelcode.contracts.evaluation_scores import (
    LayeredEvaluationReport,
    OutcomeScore,
    ScoreRecord,
    StepScore,
    TrajectoryScore,
)


class LayeredEvaluationAggregator:
    def __init__(self, sample_id: str) -> None:
        self.sample_id = sample_id
        self._steps: dict[str, list[ScoreRecord]] = {}
        self._trajectory: list[ScoreRecord] = []
        self._outcome: list[ScoreRecord] = []
        self._dimensions: dict[str, float] = {}
        self.trace_id = ""
        self.task_id = ""
        self.artifact_ids: tuple[str, ...] = ()
        self.business_outcome_id = ""
        self.risk: RiskLevel | str = RiskLevel.LOW
        self.metadata: Mapping[str, object] = {}

    def set_identity(
        self,
        *,
        trace_id: str = "",
        task_id: str = "",
        artifact_ids: tuple[str, ...] = (),
        business_outcome_id: str = "",
        risk: RiskLevel | str = RiskLevel.LOW,
        metadata: Mapping[str, object] | None = None,
    ) -> None:
        self.trace_id = trace_id
        self.task_id = task_id
        self.artifact_ids = tuple(artifact_ids)
        self.business_outcome_id = business_outcome_id
        self.risk = RiskLevel(risk)
        self.metadata = dict(metadata or {})

    def add(self, layer: EvaluationLayer | str, record: ScoreRecord, *, span_id: str = "") -> None:
        resolved = EvaluationLayer(layer)
        if resolved is EvaluationLayer.STEP:
            self._steps.setdefault(span_id or "step", []).append(record)
        elif resolved is EvaluationLayer.TRAJECTORY:
            self._trajectory.append(record)
        else:
            self._outcome.append(record)

    def dimension(self, name: str, value: float) -> None:
        self._dimensions[str(name)] = float(value)

    def build(self) -> LayeredEvaluationReport:
        return LayeredEvaluationReport(
            sample_id=self.sample_id,
            step_scores=tuple(
                StepScore(self.sample_id, span_id, tuple(records))
                for span_id, records in sorted(self._steps.items())
            ),
            trajectory=TrajectoryScore(
                self.sample_id,
                self.trace_id,
                tuple(self._trajectory),
                self._dimensions,
            ),
            outcome=OutcomeScore(
                self.sample_id,
                self.trace_id,
                self.task_id,
                tuple(self._outcome),
                self.artifact_ids,
                self.business_outcome_id,
            ),
            risk=self.risk,
            metadata=self.metadata,
        )

    def to_evaluation_report(
        self,
        candidate_id: str,
    ) -> EvaluationReport:
        layered = self.build()
        checks: list[EvaluationCheck] = []
        for step in layered.step_scores:
            checks.extend(
                _checks(f"step:{step.span_id}", step.scores))
        if layered.trajectory is not None:
            checks.extend(_checks(
                "trajectory", layered.trajectory.scores))
        if layered.outcome is not None:
            checks.extend(_checks("outcome", layered.outcome.scores))
        return EvaluationReport.from_checks(
            candidate_id,
            checks,
            metadata={
                "sample_id": self.sample_id,
                "layered_evaluation": layered.to_dict(),
            },
        )


def layered_from_evaluation_report(
    report: EvaluationReport,
    *,
    sample_id: str = "",
    trace_id: str = "",
    task_id: str = "",
    risk: RiskLevel | str = RiskLevel.LOW,
) -> LayeredEvaluationReport:
    aggregator = LayeredEvaluationAggregator(sample_id or report.candidate_id)
    aggregator.set_identity(
        trace_id=trace_id,
        task_id=task_id,
        risk=risk,
        metadata={"source_report": report.candidate_id},
    )
    for check in report.checks:
        layer = _layer_for_metric(check.name)
        aggregator.add(layer, ScoreRecord(
            scorer_id="evaluation-report",
            scorer_version="1",
            metric=check.name,
            score=check.score,
            passed=check.passed,
            threshold=check.threshold,
            evidence=tuple(item.summary for item in check.evidence),
        ))
    return aggregator.build()


def _checks(prefix: str, scores: tuple[ScoreRecord, ...]) -> list[EvaluationCheck]:
    return [
        EvaluationCheck(
            name=f"{prefix}:{score.metric}",
            passed=score.passed,
            reason=f"{score.score:g} vs {score.threshold:g}",
            score=score.score,
            threshold=score.threshold,
        )
        for score in scores
    ]


def _layer_for_metric(name: str) -> EvaluationLayer:
    normalized = name.lower()
    if any(token in normalized for token in (
        "tool", "schema", "argument", "retrieval", "context",
    )):
        return EvaluationLayer.STEP
    if any(token in normalized for token in (
        "trajectory", "workflow", "scope", "loop", "compact",
    )):
        return EvaluationLayer.TRAJECTORY
    return EvaluationLayer.OUTCOME


__all__ = [
    "LayeredEvaluationAggregator",
    "layered_from_evaluation_report",
]
