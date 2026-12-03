"""Release status, truth resolution and rollout recommendations.

Split out of ``contracts.evaluation_control``."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping

__all__ = [
    "ReleaseRecommendation",
    "ReleaseStatus",
    "ResolvedTruth",
    "RolloutPlan",
    "RolloutStage",
    "TruthClaim",
    "TruthSource",
    "_claim_value",
]


class ReleaseStatus(str, Enum):
    RECOMMENDED = "recommended"
    CONDITIONAL = "conditional"
    CANARY = "canary"
    REJECT = "reject"
    ROLLBACK = "rollback"

class RolloutStage(str, Enum):
    SHADOW = "shadow"
    CANARY = "canary"
    GRAY = "gray"
    FULL = "full"
    ROLLED_BACK = "rolled_back"

class TruthSource(str, Enum):
    USER_PREFERENCE = "user_preference"
    BUSINESS_RESULT = "business_result"
    OPERATIONAL_CONVENIENCE = "operational_convenience"
    ENVIRONMENT_EVIDENCE = "environment_evidence"
    HUMAN_REVIEW = "human_review"

@dataclass(frozen=True)
class TruthClaim:
    source: TruthSource | str
    subject_id: str
    success: bool
    confidence: float = 1.0
    evidence_refs: tuple[str, ...] = ()
    actor: str = ""
    observed_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "source", TruthSource(self.source))
        object.__setattr__(
            self, "subject_id", str(self.subject_id or "").strip())
        object.__setattr__(self, "success", bool(self.success))
        object.__setattr__(
            self, "confidence", min(1.0, max(0.0, float(self.confidence))))
        object.__setattr__(
            self, "evidence_refs",
            tuple(dict.fromkeys(self.evidence_refs)))
        object.__setattr__(
            self, "observed_at", max(0.0, float(self.observed_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

@dataclass(frozen=True)
class ResolvedTruth:
    subject_id: str
    authoritative_success: bool
    conflict: bool
    claims: tuple[TruthClaim, ...]
    reason: str = ""

    @property
    def user_preference(self) -> bool | None:
        return _claim_value(self.claims, TruthSource.USER_PREFERENCE)

    @property
    def business_result(self) -> bool | None:
        return _claim_value(self.claims, TruthSource.BUSINESS_RESULT)

    @property
    def environment_verified(self) -> bool | None:
        return _claim_value(self.claims, TruthSource.ENVIRONMENT_EVIDENCE)

@dataclass(frozen=True)
class RolloutPlan:
    stage: RolloutStage | str
    traffic_percentage: float
    observation_window_seconds: int
    min_samples: int
    rollback_on_success_rate_below: float
    rollback_on_error_rate_above: float
    rollback_on_p95_latency_ms_above: float
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "stage", RolloutStage(self.stage))
        object.__setattr__(
            self,
            "traffic_percentage",
            min(100.0, max(0.0, float(self.traffic_percentage))),
        )
        object.__setattr__(
            self,
            "observation_window_seconds",
            max(60, int(self.observation_window_seconds)),
        )
        object.__setattr__(
            self, "min_samples", max(1, int(self.min_samples)))
        for name in (
            "rollback_on_success_rate_below",
            "rollback_on_error_rate_above",
            "rollback_on_p95_latency_ms_above",
        ):
            object.__setattr__(self, name, float(getattr(self, name)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

@dataclass(frozen=True)
class ReleaseRecommendation:
    candidate_id: str
    status: ReleaseStatus | str
    reason: str
    score: float = 0.0
    required_gates: tuple[str, ...] = ()
    missing_evidence: tuple[str, ...] = ()
    rollout_plan: RolloutPlan | None = None
    rollback_plan: Mapping[str, object] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", ReleaseStatus(self.status))
        object.__setattr__(
            self, "candidate_id", str(self.candidate_id or "").strip())
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(self, "score", float(self.score))
        for name in ("required_gates", "missing_evidence"):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item) for item in getattr(self, name)
                    if str(item)
                )),
            )
        object.__setattr__(
            self, "rollback_plan",
            MappingProxyType(dict(self.rollback_plan)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "candidate_id": self.candidate_id,
            "status": ReleaseStatus(self.status).value,
            "reason": self.reason,
            "score": self.score,
            "required_gates": list(self.required_gates),
            "missing_evidence": list(self.missing_evidence),
            "rollout_plan": (
                {
                    "stage": RolloutStage(self.rollout_plan.stage).value,
                    "traffic_percentage": (
                        self.rollout_plan.traffic_percentage),
                    "observation_window_seconds": (
                        self.rollout_plan.observation_window_seconds),
                    "min_samples": self.rollout_plan.min_samples,
                }
                if self.rollout_plan is not None else None
            ),
            "rollback_plan": dict(self.rollback_plan),
            "metadata": dict(self.metadata),
        }

def _claim_value(
    claims: tuple[TruthClaim, ...],
    source: TruthSource,
) -> bool | None:
    for claim in claims:
        if TruthSource(claim.source) is source:
            return claim.success
    return None
