"""Cross-version evaluation control-plane contracts."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Iterable, Mapping

from .application import RiskLevel


class EvaluationLayer(str, Enum):
    STEP = "step"
    TRAJECTORY = "trajectory"
    OUTCOME = "outcome"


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
class EvaluationRunManifest:
    evaluation_id: str
    dataset_hash: str
    suite_hash: str
    krelcode_version: str
    python_version: str
    platform: str
    provider: str
    model: str
    generation_hash: str
    harness_release_id: str
    harness_release_hash: str
    prompt_release_id: str
    prompt_release_hash: str
    tool_catalog_hash: str
    mcp_catalog_hash: str
    retry_policy: Mapping[str, object] = field(default_factory=dict)
    permission_mode: str = ""
    sandbox_backend: str = ""
    sandbox_image_digest: str = ""
    network_policy: str = ""
    resource_limits: Mapping[str, object] = field(default_factory=dict)
    environment_digest: str = ""
    environment_template_id: str = ""
    environment_template_version: str = ""
    environment_template_digest: str = ""
    environment_backend_version: str = ""
    environment_pool_policy: Mapping[str, object] = field(
        default_factory=dict)
    reset_snapshot_id: str = ""
    reset_snapshot_digest: str = ""
    snapshot_size_bytes: int = 0
    snapshot_object_count: int = 0
    fork_parent_snapshot_id: str = ""
    dependency_lock_digest: str = ""
    service_versions: Mapping[str, object] = field(default_factory=dict)
    readiness_probe_version: str = ""
    external_state_policy_digest: str = ""
    external_state_resources: tuple[str, ...] = ()
    evaluation_bundle_digest: str = ""
    evaluation_implementation_hash: str = ""
    evaluation_policy_digest: str = ""
    experiment_arm: str = ""
    ablation_dimension: str = ""
    paired_case_id: str = ""
    environment_policy_hash: str = ""
    provider_execution_hash: str = ""
    max_concurrency: int = 1
    scorer_registry_hash: str = ""
    budget: Mapping[str, object] = field(default_factory=dict)
    trials: int = 1
    seed: int = 0
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "evaluation_id",
            str(self.evaluation_id or f"eval-{uuid.uuid4().hex[:16]}"),
        )
        for name in (
            "dataset_hash",
            "suite_hash",
            "krelcode_version",
            "python_version",
            "platform",
            "provider",
            "model",
            "generation_hash",
            "harness_release_id",
            "harness_release_hash",
            "prompt_release_id",
            "prompt_release_hash",
            "tool_catalog_hash",
            "mcp_catalog_hash",
            "permission_mode",
            "sandbox_backend",
            "sandbox_image_digest",
            "network_policy",
            "environment_digest",
            "environment_template_id",
            "environment_template_version",
            "environment_template_digest",
            "environment_backend_version",
            "reset_snapshot_id",
            "reset_snapshot_digest",
            "fork_parent_snapshot_id",
            "dependency_lock_digest",
            "readiness_probe_version",
            "external_state_policy_digest",
            "evaluation_bundle_digest",
            "evaluation_implementation_hash",
            "evaluation_policy_digest",
            "experiment_arm",
            "ablation_dimension",
            "paired_case_id",
            "environment_policy_hash",
            "provider_execution_hash",
            "scorer_registry_hash",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or ""))
        object.__setattr__(self, "trials", max(1, int(self.trials)))
        object.__setattr__(self, "seed", int(self.seed))
        object.__setattr__(
            self, "retry_policy", MappingProxyType(dict(self.retry_policy)))
        object.__setattr__(
            self, "resource_limits",
            MappingProxyType(dict(self.resource_limits)))
        object.__setattr__(
            self, "budget", MappingProxyType(dict(self.budget)))
        object.__setattr__(
            self,
            "environment_pool_policy",
            MappingProxyType(dict(self.environment_pool_policy)),
        )
        object.__setattr__(
            self,
            "service_versions",
            MappingProxyType(dict(self.service_versions)),
        )
        object.__setattr__(
            self, "max_concurrency", max(1, int(self.max_concurrency)))
        object.__setattr__(
            self, "snapshot_size_bytes", max(0, int(self.snapshot_size_bytes)))
        object.__setattr__(
            self,
            "snapshot_object_count",
            max(0, int(self.snapshot_object_count)),
        )
        object.__setattr__(
            self,
            "external_state_resources",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.external_state_resources
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    @property
    def manifest_hash(self) -> str:
        return _hash(self.to_dict(include_hash=False))

    def to_dict(self, *, include_hash: bool = True) -> dict[str, object]:
        payload: dict[str, object] = {
            "evaluation_id": self.evaluation_id,
            "dataset_hash": self.dataset_hash,
            "suite_hash": self.suite_hash,
            "krelcode_version": self.krelcode_version,
            "python_version": self.python_version,
            "platform": self.platform,
            "provider": self.provider,
            "model": self.model,
            "generation_hash": self.generation_hash,
            "harness_release_id": self.harness_release_id,
            "harness_release_hash": self.harness_release_hash,
            "prompt_release_id": self.prompt_release_id,
            "prompt_release_hash": self.prompt_release_hash,
            "tool_catalog_hash": self.tool_catalog_hash,
            "mcp_catalog_hash": self.mcp_catalog_hash,
            "retry_policy": dict(self.retry_policy),
            "permission_mode": self.permission_mode,
            "sandbox_backend": self.sandbox_backend,
            "sandbox_image_digest": self.sandbox_image_digest,
            "network_policy": self.network_policy,
            "resource_limits": dict(self.resource_limits),
            "environment_digest": self.environment_digest,
            "environment_template_id": self.environment_template_id,
            "environment_template_version": self.environment_template_version,
            "environment_template_digest": self.environment_template_digest,
            "environment_backend_version": self.environment_backend_version,
            "environment_pool_policy": dict(self.environment_pool_policy),
            "reset_snapshot_id": self.reset_snapshot_id,
            "reset_snapshot_digest": self.reset_snapshot_digest,
            "snapshot_size_bytes": self.snapshot_size_bytes,
            "snapshot_object_count": self.snapshot_object_count,
            "fork_parent_snapshot_id": self.fork_parent_snapshot_id,
            "dependency_lock_digest": self.dependency_lock_digest,
            "service_versions": dict(self.service_versions),
            "readiness_probe_version": self.readiness_probe_version,
            "external_state_policy_digest": (
                self.external_state_policy_digest),
            "external_state_resources": list(self.external_state_resources),
            "evaluation_bundle_digest": self.evaluation_bundle_digest,
            "evaluation_implementation_hash": (
                self.evaluation_implementation_hash),
            "evaluation_policy_digest": self.evaluation_policy_digest,
            "experiment_arm": self.experiment_arm,
            "ablation_dimension": self.ablation_dimension,
            "paired_case_id": self.paired_case_id,
            "environment_policy_hash": self.environment_policy_hash,
            "provider_execution_hash": self.provider_execution_hash,
            "max_concurrency": self.max_concurrency,
            "scorer_registry_hash": self.scorer_registry_hash,
            "budget": dict(self.budget),
            "trials": self.trials,
            "seed": self.seed,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }
        if include_hash:
            payload["manifest_hash"] = self.manifest_hash
        return payload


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
class ScorerDefinition:
    scorer_id: str
    version: str
    layer: EvaluationLayer | str
    metric: str
    configuration: Mapping[str, object] = field(default_factory=dict)
    calibration_dataset_hash: str = ""
    human_agreement: float = 0.0
    code_artifact_digest: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "layer", EvaluationLayer(self.layer))
        for name in (
            "scorer_id",
            "version",
            "metric",
            "calibration_dataset_hash",
            "code_artifact_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.scorer_id or not self.version:
            raise ValueError("ScorerDefinition 缺少 id/version")
        object.__setattr__(
            self,
            "configuration",
            MappingProxyType(dict(self.configuration)),
        )
        object.__setattr__(
            self,
            "human_agreement",
            min(1.0, max(0.0, float(self.human_agreement))),
        )

    @property
    def digest(self) -> str:
        return _hash({
            "scorer_id": self.scorer_id,
            "version": self.version,
            "layer": EvaluationLayer(self.layer).value,
            "metric": self.metric,
            "configuration": dict(self.configuration),
            "calibration_dataset_hash": self.calibration_dataset_hash,
            "human_agreement": self.human_agreement,
            "code_artifact_digest": self.code_artifact_digest,
        })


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


def _claim_value(
    claims: tuple[TruthClaim, ...],
    source: TruthSource,
) -> bool | None:
    for claim in claims:
        if TruthSource(claim.source) is source:
            return claim.success
    return None


def _average(values: Iterable[float]) -> float:
    items = [float(item) for item in values]
    return sum(items) / len(items) if items else 0.0


def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


__all__ = [
    "EvaluationLayer",
    "EvaluationImprovementPlan",
    "EvaluationRunManifest",
    "FailureCluster",
    "HarnessPatch",
    "LayeredEvaluationReport",
    "OutcomeScore",
    "PatchType",
    "RegressionCase",
    "RegressionCategory",
    "RegressionSet",
    "ReleaseRecommendation",
    "ReleaseStatus",
    "ResolvedTruth",
    "RolloutPlan",
    "RolloutStage",
    "ScoreRecord",
    "ScorerDefinition",
    "StepScore",
    "TrajectoryScore",
    "TruthClaim",
    "TruthSource",
]
