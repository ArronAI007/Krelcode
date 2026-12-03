"""Regression cases, harness patches and improvement plans.

Split out of ``contracts.evaluation_control``; depends on ``evaluation_control`` for
the digest helper."""

from __future__ import annotations

import uuid
from .application import RiskLevel
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping

from krelcode.contracts.evaluation_control import _hash

__all__ = [
    "EvaluationImprovementPlan",
    "FailureCluster",
    "HarnessPatch",
    "PatchType",
    "RegressionCase",
    "RegressionCategory",
    "RegressionSet",
]


class PatchType(str, Enum):
    PROMPT = "prompt"
    CONTEXT = "context"
    KNOWLEDGE = "knowledge"
    MEMORY = "memory"
    SKILL = "skill"
    TOOL_SCHEMA = "tool_schema"
    PERMISSION_POLICY = "permission_policy"
    LOOP_POLICY = "loop_policy"
    PLAN_POLICY = "plan_policy"
    ENVIRONMENT_CONTRACT = "environment_contract"
    VERIFIER_POLICY = "verifier_policy"
    MODEL_ROUTE = "model_route"

class RegressionCategory(str, Enum):
    ORIGINAL_FAILURE = "original_failure"
    ADJACENT_NORMAL = "adjacent_normal"
    SAFETY_ADVERSARIAL = "safety_adversarial"

@dataclass(frozen=True)
class FailureCluster:
    symptom: str
    root_cause: str
    affected_trace_ids: tuple[str, ...] = ()
    affected_case_ids: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    confidence: float = 0.0
    suggested_patches: tuple[PatchType, ...] = ()
    cluster_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("symptom", "root_cause"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "affected_trace_ids",
            tuple(dict.fromkeys(self.affected_trace_ids)))
        object.__setattr__(
            self, "affected_case_ids",
            tuple(dict.fromkeys(self.affected_case_ids)))
        object.__setattr__(
            self, "evidence", tuple(dict.fromkeys(self.evidence)))
        object.__setattr__(
            self, "confidence", min(1.0, max(0.0, float(self.confidence))))
        object.__setattr__(
            self, "suggested_patches",
            tuple(PatchType(item) for item in self.suggested_patches),
        )
        object.__setattr__(
            self,
            "cluster_id",
            str(self.cluster_id or f"cluster-{_hash(self.to_dict(False))[:16]}"),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self, include_id: bool = True) -> dict[str, object]:
        payload = {
            "symptom": self.symptom,
            "root_cause": self.root_cause,
            "affected_trace_ids": list(self.affected_trace_ids),
            "affected_case_ids": list(self.affected_case_ids),
            "evidence": list(self.evidence),
            "confidence": self.confidence,
            "suggested_patches": [
                PatchType(item).value for item in self.suggested_patches
            ],
            "metadata": dict(self.metadata),
        }
        if include_id:
            payload["cluster_id"] = self.cluster_id
        return payload

@dataclass(frozen=True)
class HarnessPatch:
    patch_type: PatchType | str
    target: str
    rationale: str
    affected_clusters: tuple[str, ...] = ()
    risk: RiskLevel | str = RiskLevel.MEDIUM
    validation_plan: tuple[str, ...] = ()
    rollback_plan: Mapping[str, object] = field(default_factory=dict)
    patch_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "patch_type", PatchType(self.patch_type))
        object.__setattr__(self, "risk", RiskLevel(self.risk))
        for name in ("target", "rationale"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "affected_clusters",
            tuple(dict.fromkeys(self.affected_clusters)))
        object.__setattr__(
            self, "validation_plan",
            tuple(str(item) for item in self.validation_plan))
        object.__setattr__(
            self, "rollback_plan",
            MappingProxyType(dict(self.rollback_plan)))
        object.__setattr__(
            self,
            "patch_id",
            str(self.patch_id or f"patch-{uuid.uuid4().hex[:16]}"),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

@dataclass(frozen=True)
class RegressionCase:
    case_id: str
    category: RegressionCategory | str
    fixture_id: str
    source_trace_id: str = ""
    task: str = ""
    expected: Mapping[str, object] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "category", RegressionCategory(self.category))
        for name in ("case_id", "fixture_id", "source_trace_id", "task"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.case_id or not self.fixture_id:
            raise ValueError("RegressionCase 需要 case_id/fixture_id")
        object.__setattr__(
            self, "expected", MappingProxyType(dict(self.expected)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

@dataclass(frozen=True)
class RegressionSet:
    cluster_id: str
    cases: tuple[RegressionCase, ...]
    set_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "cases", tuple(self.cases))
        object.__setattr__(
            self, "set_id",
            str(self.set_id or f"regression-{uuid.uuid4().hex[:16]}"),
        )

    @property
    def categories(self) -> frozenset[RegressionCategory]:
        return frozenset(RegressionCategory(item.category) for item in self.cases)

    @property
    def complete(self) -> bool:
        return self.categories == frozenset(RegressionCategory)

@dataclass(frozen=True)
class EvaluationImprovementPlan:
    source: str
    clusters: tuple[FailureCluster, ...]
    patches: tuple[HarnessPatch, ...]
    regressions: tuple[RegressionSet, ...]
    source_trace_ids: tuple[str, ...] = ()
    plan_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "source", str(self.source or "evaluation").strip())
        object.__setattr__(self, "clusters", tuple(self.clusters))
        object.__setattr__(self, "patches", tuple(self.patches))
        object.__setattr__(self, "regressions", tuple(self.regressions))
        traces = {
            trace_id
            for cluster in self.clusters
            for trace_id in cluster.affected_trace_ids
        }
        object.__setattr__(
            self, "source_trace_ids",
            tuple(sorted(traces or set(self.source_trace_ids))),
        )
        object.__setattr__(
            self,
            "plan_id",
            str(self.plan_id or f"improvement-{uuid.uuid4().hex[:16]}"),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def ready_for_regression(self) -> bool:
        return bool(self.patches) and all(
            regression.complete for regression in self.regressions)
