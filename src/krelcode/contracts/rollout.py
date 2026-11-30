"""Stable rollout status, attribution and environment identity contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol

from .environment import EnvironmentSnapshotRef
from .environment_dependency import DependencyDelta
from .environment_models import EnvironmentContract
from .environment_reuse import EnvironmentReuseTicket
from .environment_runtime import (
    EnvironmentLease,
    EnvironmentLoadProfile,
    EnvironmentPoolMetrics,
    ResetMode,
)
from .environment_template import EnvironmentTemplateManifest


class RolloutStatus(str, Enum):
    PASSED = "passed"
    AGENT_FAILED = "agent_failed"
    ENVIRONMENT_FAILED = "environment_failed"
    PROVIDER_FAILED = "provider_failed"
    EVALUATOR_FAILED = "evaluator_failed"
    EVALUATION_INVALID = "evaluation_invalid"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"

    @property
    def valid_for_evaluation(self) -> bool:
        """Whether the trial measured Agent behavior rather than infrastructure."""
        return self in {
            RolloutStatus.PASSED,
            RolloutStatus.AGENT_FAILED,
        }


class FailureAttribution(str, Enum):
    NONE = "none"
    AGENT = "agent"
    ENVIRONMENT = "environment"
    PROVIDER = "provider"
    EVALUATOR = "evaluator"
    USER = "user"
    UNKNOWN = "unknown"


class RolloutFailureStage(str, Enum):
    ENVIRONMENT_ACQUIRE = "environment_acquire"
    SNAPSHOT_RESTORE = "snapshot_restore"
    READINESS = "readiness"
    PROVIDER = "provider"
    MODEL_EXECUTION = "model_execution"
    TOOL_EXECUTION = "tool_execution"
    VERIFIER_SETUP = "verifier_setup"
    VERIFIER_EXECUTION = "verifier_execution"
    SCORING = "scoring"
    CLEANUP = "cleanup"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class RolloutTimings:
    queue_wait_ms: int = 0
    acquire_ms: int = 0
    prepare_ms: int = 0
    reset_ms: int = 0
    readiness_ms: int = 0
    agent_ms: int = 0
    provider_queue_ms: int = 0
    model_ttft_ms: int = 0
    model_total_ms: int = 0
    tool_execution_ms: int = 0
    verification_setup_ms: int = 0
    verification_execution_ms: int = 0
    verification_ms: int = 0
    scoring_ms: int = 0
    cleanup_ms: int = 0
    release_ms: int = 0
    total_ms: int = 0

    def __post_init__(self) -> None:
        for name in (
            "queue_wait_ms", "acquire_ms", "prepare_ms", "reset_ms",
            "readiness_ms", "agent_ms", "verification_ms", "release_ms",
            "total_ms", "provider_queue_ms", "model_ttft_ms",
            "model_total_ms", "tool_execution_ms",
            "verification_setup_ms", "verification_execution_ms",
            "scoring_ms", "cleanup_ms",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))

    def to_dict(self) -> dict[str, int]:
        return {
            name: int(getattr(self, name))
            for name in (
                "queue_wait_ms", "acquire_ms", "prepare_ms", "reset_ms",
                "readiness_ms", "agent_ms", "verification_ms",
                "release_ms", "total_ms", "provider_queue_ms",
                "model_ttft_ms", "model_total_ms", "tool_execution_ms",
                "verification_setup_ms", "verification_execution_ms",
                "scoring_ms", "cleanup_ms",
            )
        }

    @classmethod
    def from_mapping(cls, raw: object) -> "RolloutTimings":
        value = raw if isinstance(raw, Mapping) else {}
        return cls(**{
            name: _int(value.get(name))
            for name in (
                "queue_wait_ms", "acquire_ms", "prepare_ms", "reset_ms",
                "readiness_ms", "agent_ms", "verification_ms",
                "release_ms", "total_ms", "provider_queue_ms",
                "model_ttft_ms", "model_total_ms", "tool_execution_ms",
                "verification_setup_ms", "verification_execution_ms",
                "scoring_ms", "cleanup_ms",
            )
        })


@dataclass(frozen=True)
class ModelExecutionMetrics:
    provider: str = ""
    model: str = ""
    provider_version: str = ""
    region: str = ""
    replica: str = ""
    route: str = ""
    calls: int = 0
    queue_ms: int = 0
    ttft_ms_total: int = 0
    latency_ms_total: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_creation: int = 0
    retries: int = 0
    rate_limit_events: int = 0
    degraded: bool = False

    def __post_init__(self) -> None:
        for name in (
            "provider", "model", "provider_version", "region", "replica",
            "route",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        for name in (
            "calls", "queue_ms", "ttft_ms_total", "latency_ms_total",
            "input_tokens", "output_tokens", "cache_read",
            "cache_creation", "retries", "rate_limit_events",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(self, "degraded", bool(self.degraded))

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "model": self.model,
            "provider_version": self.provider_version,
            "region": self.region,
            "replica": self.replica,
            "route": self.route,
            "calls": self.calls,
            "queue_ms": self.queue_ms,
            "ttft_ms_total": self.ttft_ms_total,
            "latency_ms_total": self.latency_ms_total,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read": self.cache_read,
            "cache_creation": self.cache_creation,
            "retries": self.retries,
            "rate_limit_events": self.rate_limit_events,
            "degraded": self.degraded,
        }


@dataclass(frozen=True)
class RolloutFailureInfo:
    stage: RolloutFailureStage | str
    category: str = ""
    evidence_ref: str = ""
    retryable: bool = False
    infrastructure_related: bool = False
    evaluation_asset_related: bool = False
    detail: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "stage", RolloutFailureStage(self.stage))
        object.__setattr__(
            self, "category", str(self.category or "").strip())
        object.__setattr__(
            self, "evidence_ref", str(self.evidence_ref or "").strip())
        for name in (
            "retryable", "infrastructure_related",
            "evaluation_asset_related",
        ):
            object.__setattr__(self, name, bool(getattr(self, name)))
        object.__setattr__(
            self, "detail", MappingProxyType(dict(self.detail)))

    def to_dict(self) -> dict[str, object]:
        return {
            "stage": RolloutFailureStage(self.stage).value,
            "category": self.category,
            "evidence_ref": self.evidence_ref,
            "retryable": self.retryable,
            "infrastructure_related": self.infrastructure_related,
            "evaluation_asset_related": self.evaluation_asset_related,
            "detail": dict(self.detail),
        }


@dataclass(frozen=True)
class RolloutEnvironmentInfo:
    template_id: str = ""
    template_version: str = ""
    template_digest: str = ""
    dependency_lock_digest: str = ""
    backend: str = ""
    contract_digest: str = ""
    environment_id: str = ""
    lease_id: str = ""
    workspace_id: str = ""
    snapshot_id: str = ""
    reset_snapshot_id: str = ""
    base_snapshot_id: str = ""
    base_snapshot_digest: str = ""
    reset_generation: int = 0
    reused: bool = False
    readiness_passed: bool = False
    resource_limits: Mapping[str, object] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "template_id", "backend", "contract_digest", "environment_id",
            "lease_id", "workspace_id", "snapshot_id", "reset_snapshot_id",
            "template_version", "template_digest", "base_snapshot_id",
            "base_snapshot_digest", "dependency_lock_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "reused", bool(self.reused))
        object.__setattr__(
            self, "readiness_passed", bool(self.readiness_passed))
        object.__setattr__(
            self, "reset_generation", max(0, int(self.reset_generation)))
        object.__setattr__(
            self, "resource_limits",
            MappingProxyType(dict(self.resource_limits)),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "template_id": self.template_id,
            "template_version": self.template_version,
            "template_digest": self.template_digest,
            "dependency_lock_digest": self.dependency_lock_digest,
            "backend": self.backend,
            "contract_digest": self.contract_digest,
            "environment_id": self.environment_id,
            "lease_id": self.lease_id,
            "workspace_id": self.workspace_id,
            "snapshot_id": self.snapshot_id,
            "reset_snapshot_id": self.reset_snapshot_id,
            "base_snapshot_id": self.base_snapshot_id,
            "base_snapshot_digest": self.base_snapshot_digest,
            "reset_generation": self.reset_generation,
            "reused": self.reused,
            "readiness_passed": self.readiness_passed,
            "resource_limits": dict(self.resource_limits),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: object) -> "RolloutEnvironmentInfo":
        value = raw if isinstance(raw, Mapping) else {}
        return cls(
            template_id=str(value.get("template_id") or ""),
            template_version=str(value.get("template_version") or ""),
            template_digest=str(value.get("template_digest") or ""),
            dependency_lock_digest=str(
                value.get("dependency_lock_digest") or ""),
            backend=str(value.get("backend") or ""),
            contract_digest=str(value.get("contract_digest") or ""),
            environment_id=str(value.get("environment_id") or ""),
            lease_id=str(value.get("lease_id") or ""),
            workspace_id=str(value.get("workspace_id") or ""),
            snapshot_id=str(value.get("snapshot_id") or ""),
            reset_snapshot_id=str(value.get("reset_snapshot_id") or ""),
            base_snapshot_id=str(value.get("base_snapshot_id") or ""),
            base_snapshot_digest=str(
                value.get("base_snapshot_digest") or ""),
            reset_generation=int(str(value.get("reset_generation") or 0)),
            reused=bool(value.get("reused", False)),
            readiness_passed=bool(value.get("readiness_passed", False)),
            resource_limits=_mapping(value.get("resource_limits")),
            metadata=_mapping(value.get("metadata")),
        )


class EvaluationEnvironmentPoolPort(Protocol):
    async def acquire(
        self,
        contract: EnvironmentContract,
        *,
        task_id: str = "",
        session_id: str = "",
        restore_snapshot: EnvironmentSnapshotRef | None = None,
        load_profile: EnvironmentLoadProfile | str = ...,
        workspace_id: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> EnvironmentLease: ...

    async def acquire_template(
        self,
        template: EnvironmentTemplateManifest,
        ticket: EnvironmentReuseTicket,
        *,
        restore_snapshot: EnvironmentSnapshotRef | None = None,
        load_profile: EnvironmentLoadProfile | str = ...,
    ) -> EnvironmentLease: ...

    async def release(
        self,
        lease: EnvironmentLease,
        *,
        success: bool,
        actor: str = "",
        keep_for_reuse: bool = False,
        cleanup_evidence: Mapping[str, object] | None = None,
        dependency_delta: DependencyDelta | None = None,
        reset_snapshot: EnvironmentSnapshotRef | None = None,
        reset_mode: ResetMode | str = ResetMode.SNAPSHOT_RESTORE,
        capture_snapshot: bool | None = None,
    ) -> object: ...

    def metrics_snapshot(self) -> EnvironmentPoolMetrics: ...


def valid_rollout_status(value: object) -> RolloutStatus:
    if isinstance(value, RolloutStatus):
        return value
    try:
        return RolloutStatus(str(value or ""))
    except ValueError:
        return RolloutStatus.EVALUATOR_FAILED


def valid_failure_attribution(value: object) -> FailureAttribution:
    if isinstance(value, FailureAttribution):
        return value
    try:
        return FailureAttribution(str(value or ""))
    except ValueError:
        return FailureAttribution.UNKNOWN


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _int(value: object) -> int:
    try:
        return max(0, int(str(value or 0)))
    except (TypeError, ValueError):
        return 0


__all__ = [
    "FailureAttribution",
    "EvaluationEnvironmentPoolPort",
    "ModelExecutionMetrics",
    "RolloutEnvironmentInfo",
    "RolloutFailureInfo",
    "RolloutFailureStage",
    "RolloutStatus",
    "RolloutTimings",
    "valid_failure_attribution",
    "valid_rollout_status",
]
