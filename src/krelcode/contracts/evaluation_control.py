"""Evaluation run manifests and scorer definitions.

Split out of ``contracts.evaluation_control``; scores, regression cases and release
recommendations moved to ``evaluation_scores`` / ``evaluation_regression`` /
``evaluation_release``."""

from __future__ import annotations

import hashlib, json, time, uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping

__all__ = [
    "EvaluationLayer",
    "EvaluationRunManifest",
    "ScorerDefinition",
    "_hash",
]


class EvaluationLayer(str, Enum):
    STEP = "step"
    TRAJECTORY = "trajectory"
    OUTCOME = "outcome"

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

def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()
