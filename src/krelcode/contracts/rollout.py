"""Stable rollout status, attribution and environment identity contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol

from .environment import EnvironmentSnapshotRef
from .environment_models import EnvironmentContract
from .environment_runtime import (
    EnvironmentLease,
    EnvironmentLoadProfile,
    EnvironmentPoolMetrics,
)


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


@dataclass(frozen=True)
class RolloutTimings:
    queue_wait_ms: int = 0
    acquire_ms: int = 0
    prepare_ms: int = 0
    reset_ms: int = 0
    readiness_ms: int = 0
    agent_ms: int = 0
    verification_ms: int = 0
    release_ms: int = 0
    total_ms: int = 0

    def __post_init__(self) -> None:
        for name in (
            "queue_wait_ms", "acquire_ms", "prepare_ms", "reset_ms",
            "readiness_ms", "agent_ms", "verification_ms", "release_ms",
            "total_ms",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))

    def to_dict(self) -> dict[str, int]:
        return {
            name: int(getattr(self, name))
            for name in (
                "queue_wait_ms", "acquire_ms", "prepare_ms", "reset_ms",
                "readiness_ms", "agent_ms", "verification_ms",
                "release_ms", "total_ms",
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
                "release_ms", "total_ms",
            )
        })


@dataclass(frozen=True)
class RolloutEnvironmentInfo:
    template_id: str = ""
    backend: str = ""
    contract_digest: str = ""
    environment_id: str = ""
    lease_id: str = ""
    workspace_id: str = ""
    snapshot_id: str = ""
    reset_snapshot_id: str = ""
    reused: bool = False
    readiness_passed: bool = False
    resource_limits: Mapping[str, object] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "template_id", "backend", "contract_digest", "environment_id",
            "lease_id", "workspace_id", "snapshot_id", "reset_snapshot_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "reused", bool(self.reused))
        object.__setattr__(
            self, "readiness_passed", bool(self.readiness_passed))
        object.__setattr__(
            self, "resource_limits",
            MappingProxyType(dict(self.resource_limits)),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "template_id": self.template_id,
            "backend": self.backend,
            "contract_digest": self.contract_digest,
            "environment_id": self.environment_id,
            "lease_id": self.lease_id,
            "workspace_id": self.workspace_id,
            "snapshot_id": self.snapshot_id,
            "reset_snapshot_id": self.reset_snapshot_id,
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
            backend=str(value.get("backend") or ""),
            contract_digest=str(value.get("contract_digest") or ""),
            environment_id=str(value.get("environment_id") or ""),
            lease_id=str(value.get("lease_id") or ""),
            workspace_id=str(value.get("workspace_id") or ""),
            snapshot_id=str(value.get("snapshot_id") or ""),
            reset_snapshot_id=str(value.get("reset_snapshot_id") or ""),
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
    ) -> EnvironmentLease: ...

    async def release(
        self,
        lease: EnvironmentLease,
        *,
        success: bool,
        actor: str = "",
        keep_for_reuse: bool = False,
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
    "RolloutEnvironmentInfo",
    "RolloutStatus",
    "RolloutTimings",
    "valid_failure_attribution",
    "valid_rollout_status",
]
