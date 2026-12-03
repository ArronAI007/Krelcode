"""Persistent release candidates, batches, compatibility and canary state."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence

from krelcode.contracts.evaluation_release import RolloutStage
from .release_components import (
    ReleaseComponent,
    ReleaseComponentRequirement,
    ReleaseCompatibilityReport,
)
from .release_candidate import (
    ReleaseCandidateRecord,
    ReleaseCandidateStatus,
)


class ReleaseBatchStatus(str, Enum):
    PROPOSED = "proposed"
    ADMITTED = "admitted"
    APPROVED = "approved"
    CANARY = "canary"
    ACTIVE = "active"
    ROLLED_BACK = "rolled_back"
    REJECTED = "rejected"


class ReleaseTargetStatus(str, Enum):
    PENDING = "pending"
    ACTIVE = "active"
    FAILED = "failed"
    ROLLED_BACK = "rolled_back"


class CanaryControlAction(str, Enum):
    HOLD = "hold"
    PROMOTE = "promote"
    ROLLBACK = "rollback"


RELEASE_BATCH_TRANSITIONS: Mapping[
    ReleaseBatchStatus, frozenset[ReleaseBatchStatus]
] = MappingProxyType({
    ReleaseBatchStatus.PROPOSED: frozenset({
        ReleaseBatchStatus.ADMITTED,
        ReleaseBatchStatus.REJECTED,
    }),
    ReleaseBatchStatus.ADMITTED: frozenset({
        ReleaseBatchStatus.APPROVED,
        ReleaseBatchStatus.REJECTED,
    }),
    ReleaseBatchStatus.APPROVED: frozenset({
        ReleaseBatchStatus.CANARY,
        ReleaseBatchStatus.ACTIVE,
        ReleaseBatchStatus.ROLLED_BACK,
    }),
    ReleaseBatchStatus.CANARY: frozenset({
        ReleaseBatchStatus.ACTIVE,
        ReleaseBatchStatus.ROLLED_BACK,
    }),
    ReleaseBatchStatus.ACTIVE: frozenset({
        ReleaseBatchStatus.ROLLED_BACK,
    }),
    ReleaseBatchStatus.REJECTED: frozenset(),
    ReleaseBatchStatus.ROLLED_BACK: frozenset(),
})


class ReleaseLifecycleError(RuntimeError):
    """Release state cannot be trusted or the requested transition is invalid."""


@dataclass(frozen=True)
class ReleaseCanaryPolicy:
    traffic_percentage: float = 5.0
    gray_percentage: float = 50.0
    observation_window_seconds: float = 3600.0
    min_samples: int = 50
    rollback_on_success_rate_below: float = 0.8
    rollback_on_error_rate_above: float = 0.1
    rollback_on_p95_latency_ms_above: float = 120_000.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "traffic_percentage",
            min(100.0, max(0.0, float(self.traffic_percentage))),
        )
        object.__setattr__(
            self,
            "gray_percentage",
            min(100.0, max(
                float(self.traffic_percentage),
                float(self.gray_percentage),
            )),
        )
        object.__setattr__(
            self,
            "observation_window_seconds",
            max(0.0, float(self.observation_window_seconds)),
        )
        object.__setattr__(self, "min_samples", max(1, int(self.min_samples)))
        for name in (
            "rollback_on_success_rate_below",
            "rollback_on_error_rate_above",
            "rollback_on_p95_latency_ms_above",
        ):
            object.__setattr__(self, name, max(0.0, float(getattr(self, name))))

    def to_dict(self) -> dict[str, object]:
        return {
            "traffic_percentage": self.traffic_percentage,
            "gray_percentage": self.gray_percentage,
            "observation_window_seconds": self.observation_window_seconds,
            "min_samples": self.min_samples,
            "rollback_on_success_rate_below": (
                self.rollback_on_success_rate_below),
            "rollback_on_error_rate_above": (
                self.rollback_on_error_rate_above),
            "rollback_on_p95_latency_ms_above": (
                self.rollback_on_p95_latency_ms_above),
        }

    @classmethod
    def from_mapping(
        cls, raw: Mapping[str, object]
    ) -> "ReleaseCanaryPolicy":
        return cls(
            traffic_percentage=float(str(
                raw.get("traffic_percentage") or 5.0)),
            gray_percentage=float(str(
                raw.get("gray_percentage") or 50.0)),
            observation_window_seconds=float(str(
                raw.get("observation_window_seconds") or 3600.0)),
            min_samples=int(str(raw.get("min_samples") or 50)),
            rollback_on_success_rate_below=float(str(
                raw.get("rollback_on_success_rate_below") or 0.8)),
            rollback_on_error_rate_above=float(str(
                raw.get("rollback_on_error_rate_above") or 0.1)),
            rollback_on_p95_latency_ms_above=float(str(
                raw.get("rollback_on_p95_latency_ms_above") or 120_000.0)),
        )


@dataclass(frozen=True)
class ReleaseBatch:
    batch_id: str
    candidate_id: str
    candidate_hash: str
    status: ReleaseBatchStatus | str
    stage: RolloutStage | str = RolloutStage.SHADOW
    runtime_release_id: str = ""
    runtime_release_hash: str = ""
    admission_release_id: str = ""
    evaluation_manifest_hash: str = ""
    traffic_percentage: float = 0.0
    canary_policy: ReleaseCanaryPolicy = field(
        default_factory=ReleaseCanaryPolicy)
    compatibility: ReleaseCompatibilityReport = field(
        default_factory=lambda: ReleaseCompatibilityReport(True))
    components: tuple[ReleaseComponent, ...] = ()
    rollback_target_batch_id: str = ""
    previous_batch_id: str = ""
    reason: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    activated_at: float = 0.0
    rolled_back_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        status = ReleaseBatchStatus(self.status)
        stage = RolloutStage(self.stage)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "stage", stage)
        for name in (
            "batch_id", "candidate_id", "candidate_hash",
            "runtime_release_id", "runtime_release_hash",
            "admission_release_id", "evaluation_manifest_hash",
            "rollback_target_batch_id", "previous_batch_id", "reason",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.batch_id or not self.candidate_id:
            raise ValueError("ReleaseBatch 缺少 batch/candidate")
        object.__setattr__(
            self,
            "traffic_percentage",
            min(100.0, max(0.0, float(self.traffic_percentage))),
        )
        object.__setattr__(self, "components", tuple(self.components))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "updated_at", max(
                float(self.created_at), float(self.updated_at)))
        object.__setattr__(
            self, "activated_at", max(0.0, float(self.activated_at)))
        object.__setattr__(
            self, "rolled_back_at", max(0.0, float(self.rolled_back_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "batch_id": self.batch_id,
            "candidate_id": self.candidate_id,
            "candidate_hash": self.candidate_hash,
            "status": ReleaseBatchStatus(self.status).value,
            "stage": RolloutStage(self.stage).value,
            "runtime_release_id": self.runtime_release_id,
            "runtime_release_hash": self.runtime_release_hash,
            "admission_release_id": self.admission_release_id,
            "evaluation_manifest_hash": self.evaluation_manifest_hash,
            "traffic_percentage": self.traffic_percentage,
            "canary_policy": self.canary_policy.to_dict(),
            "compatibility": self.compatibility.to_dict(),
            "components": [item.to_dict() for item in self.components],
            "rollback_target_batch_id": self.rollback_target_batch_id,
            "previous_batch_id": self.previous_batch_id,
            "reason": self.reason,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "activated_at": self.activated_at,
            "rolled_back_at": self.rolled_back_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "ReleaseBatch":
        policy = raw.get("canary_policy")
        compatibility = raw.get("compatibility")
        components = raw.get("components")
        metadata = raw.get("metadata")
        report = compatibility if isinstance(compatibility, Mapping) else {}
        return cls(
            batch_id=str(raw.get("batch_id") or ""),
            candidate_id=str(raw.get("candidate_id") or ""),
            candidate_hash=str(raw.get("candidate_hash") or ""),
            status=str(raw.get("status") or "proposed"),
            stage=str(raw.get("stage") or "shadow"),
            runtime_release_id=str(raw.get("runtime_release_id") or ""),
            runtime_release_hash=str(
                raw.get("runtime_release_hash") or ""),
            admission_release_id=str(
                raw.get("admission_release_id") or ""),
            evaluation_manifest_hash=str(
                raw.get("evaluation_manifest_hash") or ""),
            traffic_percentage=float(str(
                raw.get("traffic_percentage") or 0.0)),
            canary_policy=ReleaseCanaryPolicy.from_mapping(
                policy if isinstance(policy, Mapping) else {}),
            compatibility=ReleaseCompatibilityReport(
                passed=bool(report.get("passed", False)),
                issues=_strings(report.get("issues")),
                build_order=_strings(report.get("build_order")),
                rollback_order=_strings(report.get("rollback_order")),
            ),
            components=tuple(
                ReleaseComponent.from_mapping(item)
                for item in components
                if isinstance(item, Mapping)
            ) if isinstance(components, list) else (),
            rollback_target_batch_id=str(
                raw.get("rollback_target_batch_id") or ""),
            previous_batch_id=str(raw.get("previous_batch_id") or ""),
            reason=str(raw.get("reason") or ""),
            created_at=float(str(raw.get("created_at") or 0.0)),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
            activated_at=float(str(raw.get("activated_at") or 0.0)),
            rolled_back_at=float(str(raw.get("rolled_back_at") or 0.0)),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )


@dataclass(frozen=True)
class ReleaseStateTransition:
    transition_id: str
    batch_id: str
    from_status: ReleaseBatchStatus | str
    to_status: ReleaseBatchStatus | str
    from_stage: RolloutStage | str
    to_stage: RolloutStage | str
    actor: str
    reason: str
    evidence: Mapping[str, object] = field(default_factory=dict)
    at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        from_status = ReleaseBatchStatus(self.from_status)
        to_status = ReleaseBatchStatus(self.to_status)
        from_stage = RolloutStage(self.from_stage)
        to_stage = RolloutStage(self.to_stage)
        object.__setattr__(self, "from_status", from_status)
        object.__setattr__(self, "to_status", to_status)
        object.__setattr__(self, "from_stage", from_stage)
        object.__setattr__(self, "to_stage", to_stage)
        for name in ("transition_id", "batch_id", "actor", "reason"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))

    def to_dict(self) -> dict[str, object]:
        return {
            "transition_id": self.transition_id,
            "batch_id": self.batch_id,
            "from_status": ReleaseBatchStatus(self.from_status).value,
            "to_status": ReleaseBatchStatus(self.to_status).value,
            "from_stage": RolloutStage(self.from_stage).value,
            "to_stage": RolloutStage(self.to_stage).value,
            "actor": self.actor,
            "reason": self.reason,
            "evidence": dict(self.evidence),
            "at": self.at,
        }

    @classmethod
    def from_mapping(
        cls, raw: Mapping[str, object]
    ) -> "ReleaseStateTransition":
        evidence = raw.get("evidence")
        return cls(
            transition_id=str(raw.get("transition_id") or ""),
            batch_id=str(raw.get("batch_id") or ""),
            from_status=str(raw.get("from_status") or "proposed"),
            to_status=str(raw.get("to_status") or "proposed"),
            from_stage=str(raw.get("from_stage") or "shadow"),
            to_stage=str(raw.get("to_stage") or "shadow"),
            actor=str(raw.get("actor") or ""),
            reason=str(raw.get("reason") or ""),
            evidence=evidence if isinstance(evidence, Mapping) else {},
            at=float(str(raw.get("at") or 0.0)),
        )


@dataclass(frozen=True)
class ReleaseTargetAcknowledgement:
    target_id: str
    batch_id: str
    status: ReleaseTargetStatus | str
    desired_release_id: str
    desired_release_hash: str
    effective_release_id: str = ""
    effective_release_hash: str = ""
    error: str = ""
    observed_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        status = ReleaseTargetStatus(self.status)
        object.__setattr__(self, "status", status)
        for name in (
            "target_id", "batch_id", "desired_release_id",
            "desired_release_hash", "effective_release_id",
            "effective_release_hash", "error",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.target_id or not self.batch_id:
            raise ValueError("ReleaseTargetAcknowledgement 缺少 target/batch")
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "target_id": self.target_id,
            "batch_id": self.batch_id,
            "status": ReleaseTargetStatus(self.status).value,
            "desired_release_id": self.desired_release_id,
            "desired_release_hash": self.desired_release_hash,
            "effective_release_id": self.effective_release_id,
            "effective_release_hash": self.effective_release_hash,
            "error": self.error,
            "observed_at": self.observed_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls, raw: Mapping[str, object]
    ) -> "ReleaseTargetAcknowledgement":
        metadata = raw.get("metadata")
        return cls(
            target_id=str(raw.get("target_id") or ""),
            batch_id=str(raw.get("batch_id") or ""),
            status=str(raw.get("status") or "pending"),
            desired_release_id=str(
                raw.get("desired_release_id") or ""),
            desired_release_hash=str(
                raw.get("desired_release_hash") or ""),
            effective_release_id=str(
                raw.get("effective_release_id") or ""),
            effective_release_hash=str(
                raw.get("effective_release_hash") or ""),
            error=str(raw.get("error") or ""),
            observed_at=float(str(raw.get("observed_at") or 0.0)),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )


@dataclass(frozen=True)
class CanaryControlDecision:
    action: CanaryControlAction | str
    stage: RolloutStage | str
    next_stage: RolloutStage | None = None
    traffic_percentage: float = 0.0
    reason: str = ""
    metrics: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        action = CanaryControlAction(self.action)
        stage = RolloutStage(self.stage)
        object.__setattr__(self, "action", action)
        object.__setattr__(self, "stage", stage)
        if self.next_stage is not None:
            next_stage = RolloutStage(self.next_stage)
            object.__setattr__(self, "next_stage", next_stage)
        object.__setattr__(
            self, "traffic_percentage",
            min(100.0, max(0.0, float(self.traffic_percentage))))
        object.__setattr__(
            self,
            "metrics",
            MappingProxyType({
                str(key): float(value)
                for key, value in self.metrics.items()
            }),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "action": CanaryControlAction(self.action).value,
            "stage": RolloutStage(self.stage).value,
            "next_stage": (
                RolloutStage(self.next_stage).value
                if self.next_stage is not None else None),
            "traffic_percentage": self.traffic_percentage,
            "reason": self.reason,
            "metrics": dict(self.metrics),
        }


@dataclass(frozen=True)
class ReleaseRoutingDecision:
    selected_batch_id: str
    selected_release_id: str
    selected_release_hash: str
    current_batch_id: str = ""
    current_release_id: str = ""
    canary: bool = False
    bucket: float = 1.0
    reason: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "selected_batch_id": self.selected_batch_id,
            "selected_release_id": self.selected_release_id,
            "selected_release_hash": self.selected_release_hash,
            "current_batch_id": self.current_batch_id,
            "current_release_id": self.current_release_id,
            "canary": self.canary,
            "bucket": self.bucket,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ReleaseRollbackPlan:
    batch_id: str
    rollback_target_batch_id: str
    rollback_release_id: str
    rollback_release_hash: str
    component_order: tuple[str, ...]
    target_ids: tuple[str, ...] = ()
    reason: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "component_order", tuple(self.component_order))
        object.__setattr__(self, "target_ids", tuple(self.target_ids))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "batch_id": self.batch_id,
            "rollback_target_batch_id": self.rollback_target_batch_id,
            "rollback_release_id": self.rollback_release_id,
            "rollback_release_hash": self.rollback_release_hash,
            "component_order": list(self.component_order),
            "target_ids": list(self.target_ids),
            "reason": self.reason,
            "metadata": dict(self.metadata),
        }


class ReleaseControlStorePort(Protocol):
    def save_candidate(self, candidate: ReleaseCandidateRecord) -> None: ...

    def save_batch(
        self,
        batch: ReleaseBatch,
        *,
        transition: ReleaseStateTransition | None = None,
        expected_updated_at: float | None = None,
    ) -> None: ...

    def save_acknowledgement(
        self, acknowledgement: ReleaseTargetAcknowledgement) -> None: ...

    def get_candidate(
        self, candidate_id: str
    ) -> ReleaseCandidateRecord | None: ...

    def get_batch(self, batch_id: str) -> ReleaseBatch | None: ...

    def list_candidates(self) -> tuple[ReleaseCandidateRecord, ...]: ...

    def list_batches(self) -> tuple[ReleaseBatch, ...]: ...

    def list_transitions(
        self, batch_id: str = ""
    ) -> tuple[ReleaseStateTransition, ...]: ...

    def list_acknowledgements(
        self, batch_id: str = ""
    ) -> tuple[ReleaseTargetAcknowledgement, ...]: ...


def transition_release_batch(
    batch: ReleaseBatch,
    target: ReleaseBatchStatus | str,
    *,
    actor: str,
    reason: str = "",
    evidence: Mapping[str, object] | None = None,
    traffic_percentage: float | None = None,
    now: float | None = None,
) -> tuple[ReleaseBatch, ReleaseStateTransition]:
    source = ReleaseBatchStatus(batch.status)
    selected = ReleaseBatchStatus(target)
    if (
        selected is not source
        and selected not in RELEASE_BATCH_TRANSITIONS[source]
    ):
        raise ReleaseLifecycleError(
            f"非法 Release 状态转换: {source.value} -> {selected.value}")
    timestamp = time.time() if now is None else float(now)
    stage = {
        ReleaseBatchStatus.PROPOSED: RolloutStage.SHADOW,
        ReleaseBatchStatus.ADMITTED: RolloutStage.SHADOW,
        ReleaseBatchStatus.APPROVED: RolloutStage.SHADOW,
        ReleaseBatchStatus.CANARY: RolloutStage.CANARY,
        ReleaseBatchStatus.ACTIVE: RolloutStage.FULL,
        ReleaseBatchStatus.ROLLED_BACK: RolloutStage.ROLLED_BACK,
        ReleaseBatchStatus.REJECTED: batch.stage,
    }[selected]
    percentage = (
        float(traffic_percentage)
        if traffic_percentage is not None
        else batch.canary_policy.traffic_percentage
        if selected is ReleaseBatchStatus.CANARY
        else 100.0 if selected is ReleaseBatchStatus.ACTIVE
        else 0.0 if selected is ReleaseBatchStatus.ROLLED_BACK
        else batch.traffic_percentage
    )
    updated = replace(
        batch,
        status=selected,
        stage=stage,
        traffic_percentage=min(100.0, max(0.0, percentage)),
        reason=str(reason or batch.reason),
        updated_at=timestamp,
        activated_at=(
            timestamp if selected is ReleaseBatchStatus.ACTIVE
            else batch.activated_at),
        rolled_back_at=(
            timestamp if selected is ReleaseBatchStatus.ROLLED_BACK
            else batch.rolled_back_at),
    )
    transition = ReleaseStateTransition(
        transition_id="release-transition-" + _digest({
            "batch": batch.batch_id,
            "from": source.value,
            "to": selected.value,
            "at": timestamp,
        })[:16],
        batch_id=batch.batch_id,
        from_status=source,
        to_status=selected,
        from_stage=batch.stage,
        to_stage=stage,
        actor=actor,
        reason=reason,
        evidence=evidence or {},
        at=timestamp,
    )
    return updated, transition


def evaluate_canary_control(
    policy: ReleaseCanaryPolicy,
    *,
    stage: RolloutStage | str,
    total: int,
    success_rate: float,
    error_rate: float,
    p95_latency_ms: float,
) -> CanaryControlDecision:
    current = RolloutStage(stage)
    metrics = {
        "total": float(max(0, int(total))),
        "success_rate": float(success_rate),
        "error_rate": float(error_rate),
        "p95_latency_ms": float(p95_latency_ms),
    }
    if total < policy.min_samples:
        return CanaryControlDecision(
            CanaryControlAction.HOLD,
            current,
            traffic_percentage=(
                policy.traffic_percentage
                if current is RolloutStage.CANARY
                else policy.gray_percentage
                if current is RolloutStage.GRAY else 100.0
            ),
            reason="insufficient canary samples",
            metrics=metrics,
        )
    if (
        success_rate < policy.rollback_on_success_rate_below
        or error_rate > policy.rollback_on_error_rate_above
        or p95_latency_ms > policy.rollback_on_p95_latency_ms_above
    ):
        return CanaryControlDecision(
            CanaryControlAction.ROLLBACK,
            current,
            next_stage=RolloutStage.ROLLED_BACK,
            traffic_percentage=0.0,
            reason="canary thresholds breached",
            metrics=metrics,
        )
    if current in {RolloutStage.CANARY, RolloutStage.SHADOW}:
        return CanaryControlDecision(
            CanaryControlAction.PROMOTE,
            current,
            next_stage=RolloutStage.GRAY,
            traffic_percentage=policy.gray_percentage,
            reason="canary thresholds passed",
            metrics=metrics,
        )
    if current is RolloutStage.GRAY:
        return CanaryControlDecision(
            CanaryControlAction.PROMOTE,
            current,
            next_stage=RolloutStage.FULL,
            traffic_percentage=100.0,
            reason="gray thresholds passed",
            metrics=metrics,
        )
    return CanaryControlDecision(
        CanaryControlAction.PROMOTE,
        current,
        next_stage=RolloutStage.FULL,
        traffic_percentage=100.0,
        reason="release already fully promoted",
        metrics=metrics,
    )


def canary_bucket(routing_key: str, batch_id: str) -> float:
    digest = hashlib.sha256(
        f"{batch_id}:{routing_key}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / float(2**64)


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value else ()
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(
        str(item).strip() for item in value if str(item).strip()))


def _digest(value: object) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


__all__ = [
    "CanaryControlAction",
    "CanaryControlDecision",
    "RELEASE_BATCH_TRANSITIONS",
    "ReleaseBatch",
    "ReleaseBatchStatus",
    "ReleaseCandidateRecord",
    "ReleaseCandidateStatus",
    "ReleaseCanaryPolicy",
    "ReleaseComponent",
    "ReleaseComponentRequirement",
    "ReleaseCompatibilityReport",
    "ReleaseControlStorePort",
    "ReleaseLifecycleError",
    "ReleaseRollbackPlan",
    "ReleaseRoutingDecision",
    "ReleaseStateTransition",
    "ReleaseTargetAcknowledgement",
    "ReleaseTargetStatus",
    "canary_bucket",
    "evaluate_canary_control",
    "transition_release_batch",
]
