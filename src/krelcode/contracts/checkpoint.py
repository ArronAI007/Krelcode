"""Checkpoint policy, recovery objectives and operational metrics."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping


class CheckpointTrigger(str, Enum):
    TURN_START = "turn_start"
    TURN_END = "turn_end"
    COMPACTION = "compaction"
    SIDE_EFFECT_BEFORE = "side_effect_before"
    SIDE_EFFECT_AFTER = "side_effect_after"
    WAITING = "waiting"
    APPROVAL = "approval"
    WORKSPACE_CHANGE = "workspace_change"
    HANDOFF = "handoff"
    MANUAL = "manual"
    RECOVERY = "recovery"


class CheckpointRiskClass(str, Enum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    CRITICAL = "critical"


@dataclass(frozen=True)
class RecoveryObjective:
    state_rpo_seconds: float = 0.0
    context_rpo_seconds: float = 3_600.0
    workspace_rpo_seconds: float = 300.0
    max_checkpoint_lag_events: int = 100
    max_unknown_side_effects: int = 0

    def __post_init__(self) -> None:
        for name in (
            "state_rpo_seconds",
            "context_rpo_seconds",
            "workspace_rpo_seconds",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self, "max_checkpoint_lag_events",
            max(0, int(self.max_checkpoint_lag_events)),
        )
        object.__setattr__(
            self, "max_unknown_side_effects",
            max(0, int(self.max_unknown_side_effects)),
        )

    def evaluate(
        self,
        *,
        state_lag_seconds: float,
        context_lag_seconds: float,
        workspace_lag_seconds: float,
        checkpoint_lag_events: int,
        unknown_side_effects: int,
    ) -> "RecoveryObjectiveEvaluation":
        checks = {
            "state_rpo": state_lag_seconds <= self.state_rpo_seconds,
            "context_rpo": context_lag_seconds <= self.context_rpo_seconds,
            "workspace_rpo": (
                workspace_lag_seconds <= self.workspace_rpo_seconds),
            "checkpoint_event_lag": (
                checkpoint_lag_events <= self.max_checkpoint_lag_events),
            "unknown_side_effects": (
                unknown_side_effects <= self.max_unknown_side_effects),
        }
        return RecoveryObjectiveEvaluation(
            passed=all(checks.values()),
            checks=checks,
            state_lag_seconds=state_lag_seconds,
            context_lag_seconds=context_lag_seconds,
            workspace_lag_seconds=workspace_lag_seconds,
            checkpoint_lag_events=checkpoint_lag_events,
            unknown_side_effects=unknown_side_effects,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "state_rpo_seconds": self.state_rpo_seconds,
            "context_rpo_seconds": self.context_rpo_seconds,
            "workspace_rpo_seconds": self.workspace_rpo_seconds,
            "max_checkpoint_lag_events": self.max_checkpoint_lag_events,
            "max_unknown_side_effects": self.max_unknown_side_effects,
        }


@dataclass(frozen=True)
class RecoveryObjectiveEvaluation:
    passed: bool
    checks: Mapping[str, bool] = field(default_factory=dict)
    state_lag_seconds: float = 0.0
    context_lag_seconds: float = 0.0
    workspace_lag_seconds: float = 0.0
    checkpoint_lag_events: int = 0
    unknown_side_effects: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "passed", bool(self.passed))
        object.__setattr__(
            self,
            "checks",
            MappingProxyType({
                str(key): bool(value)
                for key, value in self.checks.items()
            }),
        )
        for name in (
            "state_lag_seconds", "context_lag_seconds",
            "workspace_lag_seconds",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self, "checkpoint_lag_events",
            max(0, int(self.checkpoint_lag_events)),
        )
        object.__setattr__(
            self, "unknown_side_effects",
            max(0, int(self.unknown_side_effects)),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "passed": self.passed,
            "checks": dict(self.checks),
            "state_lag_seconds": self.state_lag_seconds,
            "context_lag_seconds": self.context_lag_seconds,
            "workspace_lag_seconds": self.workspace_lag_seconds,
            "checkpoint_lag_events": self.checkpoint_lag_events,
            "unknown_side_effects": self.unknown_side_effects,
        }


@dataclass(frozen=True)
class CheckpointDecision:
    should_checkpoint: bool
    required: bool = False
    reason: str = ""
    trigger: CheckpointTrigger | str = CheckpointTrigger.MANUAL
    lag_events: int = 0
    lag_seconds: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "trigger", CheckpointTrigger(self.trigger))
        object.__setattr__(
            self, "should_checkpoint", bool(self.should_checkpoint))
        object.__setattr__(self, "required", bool(self.required))
        object.__setattr__(
            self, "reason", str(self.reason or "").strip())
        object.__setattr__(
            self, "lag_events", max(0, int(self.lag_events)))
        object.__setattr__(
            self, "lag_seconds", max(0.0, float(self.lag_seconds)))

    def to_dict(self) -> dict[str, object]:
        return {
            "should_checkpoint": self.should_checkpoint,
            "required": self.required,
            "reason": self.reason,
            "trigger": CheckpointTrigger(self.trigger).value,
            "lag_events": self.lag_events,
            "lag_seconds": self.lag_seconds,
        }


@dataclass(frozen=True)
class CheckpointRetentionPolicy:
    retain_last: int = 20
    retain_safe_checkpoints: int = 2
    retain_seconds: float = 30 * 24 * 60 * 60.0
    retain_unknown_side_effects: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "retain_last", max(1, int(self.retain_last)))
        object.__setattr__(
            self, "retain_safe_checkpoints",
            max(1, int(self.retain_safe_checkpoints)),
        )
        object.__setattr__(
            self, "retain_seconds",
            max(0.0, float(self.retain_seconds)),
        )
        object.__setattr__(
            self, "retain_unknown_side_effects",
            bool(self.retain_unknown_side_effects),
        )


@dataclass(frozen=True)
class CheckpointPolicy:
    objective: RecoveryObjective = field(
        default_factory=RecoveryObjective)
    risk_class: CheckpointRiskClass | str = CheckpointRiskClass.NORMAL
    minimum_interval_seconds: float = 5.0
    maximum_interval_seconds: float = 30 * 60.0
    maximum_event_interval: int = 100
    force_triggers: tuple[CheckpointTrigger, ...] = (
        CheckpointTrigger.SIDE_EFFECT_BEFORE,
        CheckpointTrigger.SIDE_EFFECT_AFTER,
        CheckpointTrigger.WAITING,
        CheckpointTrigger.APPROVAL,
        CheckpointTrigger.WORKSPACE_CHANGE,
        CheckpointTrigger.HANDOFF,
        CheckpointTrigger.MANUAL,
        CheckpointTrigger.RECOVERY,
    )
    retention: CheckpointRetentionPolicy = field(
        default_factory=CheckpointRetentionPolicy)
    incremental_min_samples: int = 5
    incremental_size_threshold_bytes: int = 1_048_576
    incremental_write_threshold_ms: float = 50.0
    incremental_restore_threshold_ms: float = 100.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "risk_class", CheckpointRiskClass(self.risk_class))
        object.__setattr__(
            self,
            "minimum_interval_seconds",
            max(0.0, float(self.minimum_interval_seconds)),
        )
        object.__setattr__(
            self,
            "maximum_interval_seconds",
            max(
                self.minimum_interval_seconds,
                float(self.maximum_interval_seconds),
            ),
        )
        object.__setattr__(
            self,
            "maximum_event_interval",
            max(1, int(self.maximum_event_interval)),
        )
        object.__setattr__(
            self,
            "force_triggers",
            tuple(
                CheckpointTrigger(item) for item in self.force_triggers),
        )
        object.__setattr__(
            self,
            "incremental_min_samples",
            max(1, int(self.incremental_min_samples)),
        )
        object.__setattr__(
            self,
            "incremental_size_threshold_bytes",
            max(0, int(self.incremental_size_threshold_bytes)),
        )
        object.__setattr__(
            self,
            "incremental_write_threshold_ms",
            max(0.0, float(self.incremental_write_threshold_ms)),
        )
        object.__setattr__(
            self,
            "incremental_restore_threshold_ms",
            max(0.0, float(self.incremental_restore_threshold_ms)),
        )

    def decide(
        self,
        *,
        trigger: CheckpointTrigger | str,
        now: float,
        last_checkpoint_at: float,
        last_checkpoint_event_sequence: int,
        current_event_sequence: int,
    ) -> CheckpointDecision:
        resolved = CheckpointTrigger(trigger)
        lag_events = max(
            0,
            int(current_event_sequence)
            - max(0, int(last_checkpoint_event_sequence)),
        )
        lag_seconds = (
            max(0.0, float(now) - float(last_checkpoint_at))
            if last_checkpoint_at > 0 else float("inf")
        )
        forced = resolved in self.force_triggers
        if forced:
            return CheckpointDecision(
                True,
                True,
                f"trigger {resolved.value} is forced",
                resolved,
                lag_events,
                min(lag_seconds, 10**9),
            )
        if last_checkpoint_at <= 0:
            return CheckpointDecision(
                True, True, "no previous checkpoint", resolved,
                lag_events, 0.0)
        if lag_events >= self.maximum_event_interval:
            return CheckpointDecision(
                True, True, "event interval exceeded", resolved,
                lag_events, lag_seconds)
        if lag_seconds >= self.maximum_interval_seconds:
            return CheckpointDecision(
                True, True, "time interval exceeded", resolved,
                lag_events, lag_seconds)
        if lag_seconds < self.minimum_interval_seconds:
            return CheckpointDecision(
                False, False, "minimum interval has not elapsed", resolved,
                lag_events, lag_seconds)
        return CheckpointDecision(
            True, False, "checkpoint interval reached", resolved,
            lag_events, lag_seconds)


@dataclass(frozen=True)
class CheckpointMetrics:
    task_id: str
    checkpoint_id: str
    bundle_id: str
    trigger: CheckpointTrigger | str
    created_at: float = field(default_factory=time.time)
    size_bytes: int = 0
    write_duration_ms: float = 0.0
    restore_duration_ms: float = 0.0
    lag_events: int = 0
    lag_seconds: float = 0.0
    state_sequence: int = 0
    context_rpo_seconds: float = 0.0
    workspace_rpo_seconds: float = 0.0
    objective_passed: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("task_id", "checkpoint_id", "bundle_id"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.task_id:
            raise ValueError("CheckpointMetrics.task_id 不能为空")
        object.__setattr__(
            self, "trigger", CheckpointTrigger(self.trigger))
        for name in (
            "write_duration_ms", "restore_duration_ms", "lag_seconds",
            "context_rpo_seconds", "workspace_rpo_seconds",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        for name in ("size_bytes", "lag_events", "state_sequence"):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "objective_passed", bool(self.objective_passed))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "checkpoint_id": self.checkpoint_id,
            "bundle_id": self.bundle_id,
            "trigger": CheckpointTrigger(self.trigger).value,
            "created_at": self.created_at,
            "size_bytes": self.size_bytes,
            "write_duration_ms": self.write_duration_ms,
            "restore_duration_ms": self.restore_duration_ms,
            "lag_events": self.lag_events,
            "lag_seconds": self.lag_seconds,
            "state_sequence": self.state_sequence,
            "context_rpo_seconds": self.context_rpo_seconds,
            "workspace_rpo_seconds": self.workspace_rpo_seconds,
            "objective_passed": self.objective_passed,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "CheckpointMetrics":
        metadata = raw.get("metadata")
        return cls(
            task_id=str(raw.get("task_id") or ""),
            checkpoint_id=str(raw.get("checkpoint_id") or ""),
            bundle_id=str(raw.get("bundle_id") or ""),
            trigger=str(raw.get("trigger") or "manual"),
            created_at=float(str(raw.get("created_at") or 0.0)),
            size_bytes=int(str(raw.get("size_bytes") or 0)),
            write_duration_ms=float(str(
                raw.get("write_duration_ms") or 0.0)),
            restore_duration_ms=float(str(
                raw.get("restore_duration_ms") or 0.0)),
            lag_events=int(str(raw.get("lag_events") or 0)),
            lag_seconds=float(str(raw.get("lag_seconds") or 0.0)),
            state_sequence=int(str(raw.get("state_sequence") or 0)),
            context_rpo_seconds=float(str(
                raw.get("context_rpo_seconds") or 0.0)),
            workspace_rpo_seconds=float(str(
                raw.get("workspace_rpo_seconds") or 0.0)),
            objective_passed=bool(raw.get("objective_passed", True)),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
        )


@dataclass(frozen=True)
class CheckpointMetricsSummary:
    task_id: str
    sample_count: int = 0
    average_size_bytes: float = 0.0
    average_write_duration_ms: float = 0.0
    average_restore_duration_ms: float = 0.0
    max_lag_events: int = 0
    max_lag_seconds: float = 0.0
    objective_breach_count: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "sample_count": self.sample_count,
            "average_size_bytes": self.average_size_bytes,
            "average_write_duration_ms": self.average_write_duration_ms,
            "average_restore_duration_ms": self.average_restore_duration_ms,
            "max_lag_events": self.max_lag_events,
            "max_lag_seconds": self.max_lag_seconds,
            "objective_breach_count": self.objective_breach_count,
        }


@dataclass(frozen=True)
class IncrementalCheckpointDecision:
    enabled: bool
    reason: str
    sample_count: int = 0
    average_size_bytes: float = 0.0
    average_write_duration_ms: float = 0.0
    average_restore_duration_ms: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return {
            "enabled": self.enabled,
            "reason": self.reason,
            "sample_count": self.sample_count,
            "average_size_bytes": self.average_size_bytes,
            "average_write_duration_ms": self.average_write_duration_ms,
            "average_restore_duration_ms": self.average_restore_duration_ms,
        }


@dataclass(frozen=True)
class CheckpointPruneResult:
    task_id: str
    candidate_ids: tuple[str, ...] = ()
    deleted_ids: tuple[str, ...] = ()
    protected_ids: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "candidate_ids": list(self.candidate_ids),
            "deleted_ids": list(self.deleted_ids),
            "protected_ids": list(self.protected_ids),
            "errors": list(self.errors),
        }


def decide_incremental_checkpoint(
    summary: CheckpointMetricsSummary,
    policy: CheckpointPolicy,
) -> IncrementalCheckpointDecision:
    if summary.sample_count < policy.incremental_min_samples:
        return IncrementalCheckpointDecision(
            False,
            "insufficient checkpoint metrics",
            summary.sample_count,
            summary.average_size_bytes,
            summary.average_write_duration_ms,
            summary.average_restore_duration_ms,
        )
    size_pressure = (
        summary.average_size_bytes
        >= policy.incremental_size_threshold_bytes
    )
    write_pressure = (
        summary.average_write_duration_ms
        >= policy.incremental_write_threshold_ms
    )
    restore_pressure = (
        summary.average_restore_duration_ms
        >= policy.incremental_restore_threshold_ms
    )
    enabled = size_pressure and (write_pressure or restore_pressure)
    return IncrementalCheckpointDecision(
        enabled,
        (
            "checkpoint size and latency exceed incremental thresholds"
            if enabled
            else "full checkpoint remains within measured thresholds"
        ),
        summary.sample_count,
        summary.average_size_bytes,
        summary.average_write_duration_ms,
        summary.average_restore_duration_ms,
    )

__all__ = [
    "CheckpointDecision",
    "CheckpointMetrics",
    "CheckpointMetricsSummary",
    "CheckpointPolicy",
    "CheckpointPruneResult",
    "CheckpointRetentionPolicy",
    "CheckpointRiskClass",
    "CheckpointTrigger",
    "IncrementalCheckpointDecision",
    "RecoveryObjective",
    "RecoveryObjectiveEvaluation",
    "decide_incremental_checkpoint",
]
