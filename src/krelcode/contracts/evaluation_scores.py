"""Layered evaluation scores and reports.

Split out of ``contracts.evaluation_control``."""

from __future__ import annotations

from .application import RiskLevel
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Iterable, Mapping

__all__ = [
    "LayeredEvaluationReport",
    "OutcomeScore",
    "ScoreRecord",
    "StepScore",
    "TrajectoryScore",
    "_average",
]


@dataclass(frozen=True)
class ScoreRecord:
    scorer_id: str
    scorer_version: str
    metric: str
    score: float
    passed: bool
    threshold: float = 0.0
    evidence: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("scorer_id", "scorer_version", "metric"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "score", float(self.score))
        object.__setattr__(self, "passed", bool(self.passed))
        object.__setattr__(self, "threshold", float(self.threshold))
        object.__setattr__(
            self, "evidence", tuple(str(item) for item in self.evidence))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "scorer_id": self.scorer_id,
            "scorer_version": self.scorer_version,
            "metric": self.metric,
            "score": self.score,
            "passed": self.passed,
            "threshold": self.threshold,
            "evidence": list(self.evidence),
            "metadata": dict(self.metadata),
        }

@dataclass(frozen=True)
class StepScore:
    sample_id: str
    span_id: str
    scores: tuple[ScoreRecord, ...] = ()

    @property
    def passed(self) -> bool:
        return all(item.passed for item in self.scores)

    @property
    def score(self) -> float:
        return _average(item.score for item in self.scores)

@dataclass(frozen=True)
class TrajectoryScore:
    sample_id: str
    trace_id: str
    scores: tuple[ScoreRecord, ...] = ()
    dimensions: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "dimensions",
            MappingProxyType({
                str(key): float(value)
                for key, value in self.dimensions.items()
            }),
        )

    @property
    def passed(self) -> bool:
        return all(item.passed for item in self.scores)

    @property
    def score(self) -> float:
        return _average(item.score for item in self.scores)

@dataclass(frozen=True)
class OutcomeScore:
    sample_id: str
    trace_id: str
    task_id: str
    scores: tuple[ScoreRecord, ...] = ()
    artifact_ids: tuple[str, ...] = ()
    business_outcome_id: str = ""

    @property
    def passed(self) -> bool:
        return all(item.passed for item in self.scores)

    @property
    def score(self) -> float:
        return _average(item.score for item in self.scores)

@dataclass(frozen=True)
class LayeredEvaluationReport:
    sample_id: str
    step_scores: tuple[StepScore, ...] = ()
    trajectory: TrajectoryScore | None = None
    outcome: OutcomeScore | None = None
    risk: RiskLevel | str = RiskLevel.LOW
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "risk", RiskLevel(self.risk))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def passed(self) -> bool:
        return (
            all(item.passed for item in self.step_scores)
            and (self.trajectory is None or self.trajectory.passed)
            and (self.outcome is None or self.outcome.passed)
        )

    @property
    def score(self) -> float:
        values = [item.score for item in self.step_scores]
        if self.trajectory is not None:
            values.append(self.trajectory.score)
        if self.outcome is not None:
            values.append(self.outcome.score)
        return _average(values)

    def to_dict(self) -> dict[str, object]:
        return {
            "sample_id": self.sample_id,
            "passed": self.passed,
            "score": self.score,
            "risk": RiskLevel(self.risk).value,
            "steps": [
                {
                    "span_id": item.span_id,
                    "passed": item.passed,
                    "score": item.score,
                    "scores": [score.to_dict() for score in item.scores],
                }
                for item in self.step_scores
            ],
            "trajectory": (
                {
                    "passed": self.trajectory.passed,
                    "score": self.trajectory.score,
                    "dimensions": dict(self.trajectory.dimensions),
                }
                if self.trajectory is not None else None
            ),
            "outcome": (
                {
                    "passed": self.outcome.passed,
                    "score": self.outcome.score,
                    "artifacts": list(self.outcome.artifact_ids),
                    "business_outcome_id": self.outcome.business_outcome_id,
                }
                if self.outcome is not None else None
            ),
            "metadata": dict(self.metadata),
        }

def _average(values: Iterable[float]) -> float:
    items = [float(item) for item in values]
    return sum(items) / len(items) if items else 0.0
