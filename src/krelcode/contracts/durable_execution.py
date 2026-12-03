"""Durable task location, takeover and recovery metrics."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping

from krelcode.contracts.task_lifecycle import TaskEventCursor


class TakeoverMode(str, Enum):
    EXPIRED_LEASE = "expired_lease"
    HANDOFF = "handoff"
    UPGRADE = "upgrade"
    FORCE_PREEMPT = "force_preempt"


class TakeoverOutcome(str, Enum):
    SUCCESS = "success"
    NO_TASK = "no_task"
    BLOCKED = "blocked"
    CONFLICT = "conflict"
    FAILED = "failed"


class StateTemperature(str, Enum):
    HOT = "hot"
    WARM = "warm"
    COLD = "cold"


@dataclass(frozen=True)
class StateTierPolicy:
    warm_after_seconds: float = 86_400.0
    cold_after_seconds: float = 7 * 86_400.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "warm_after_seconds",
            max(0.0, float(self.warm_after_seconds)))
        object.__setattr__(
            self, "cold_after_seconds",
            max(self.warm_after_seconds, float(self.cold_after_seconds)))

    def classify(
        self,
        *,
        terminal: bool,
        updated_at: float,
        now: float | None = None,
    ) -> StateTemperature:
        if not terminal:
            return StateTemperature.HOT
        age = max(0.0, float(now or time.time()) - float(updated_at))
        if age >= self.cold_after_seconds:
            return StateTemperature.COLD
        if age >= self.warm_after_seconds:
            return StateTemperature.WARM
        return StateTemperature.HOT


@dataclass(frozen=True)
class StateTierMigrationResult:
    task_id: str
    temperature: StateTemperature | str
    archive_path: str = ""
    digest: str = ""
    verified: bool = False
    pointer_switched: bool = False
    hot_deleted: bool = False
    archived_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "temperature", StateTemperature(self.temperature))
        for name in ("task_id", "archive_path", "digest"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "archived_at", max(0.0, float(self.archived_at)))

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "temperature": StateTemperature(self.temperature).value,
            "archive_path": self.archive_path,
            "digest": self.digest,
            "verified": self.verified,
            "pointer_switched": self.pointer_switched,
            "hot_deleted": self.hot_deleted,
            "archived_at": self.archived_at,
        }


@dataclass(frozen=True)
class DurableTaskLocation:
    task_id: str
    state_location: str = ""
    state_generation: int = 0
    event_cursor: TaskEventCursor = field(default_factory=TaskEventCursor)
    latest_checkpoint_id: str = ""
    latest_bundle_id: str = ""
    workspace_id: str = ""
    workspace_generation: int = 0
    workspace_snapshot_id: str = ""
    artifact_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    execution_epoch: int = 0
    fence_token: str = ""
    worker_id: str = ""
    lease_id: str = ""
    state_available: bool = False
    bundle_available: bool = False
    trusted: bool = False
    issues: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in (
            "task_id", "state_location", "latest_checkpoint_id",
            "latest_bundle_id", "workspace_id", "workspace_snapshot_id",
            "fence_token", "worker_id", "lease_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.task_id:
            raise ValueError("DurableTaskLocation.task_id 不能为空")
        for name in (
            "state_generation", "workspace_generation", "execution_epoch",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        for name in ("artifact_refs", "evidence_refs", "issues"):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip() for item in getattr(self, name)
                    if str(item).strip()
                )),
            )
        object.__setattr__(
            self, "state_available", bool(self.state_available))
        object.__setattr__(
            self, "bundle_available", bool(self.bundle_available))
        object.__setattr__(self, "trusted", bool(self.trusted))

    @property
    def recoverable(self) -> bool:
        return self.trusted and (
            self.state_available or self.bundle_available)

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "state_location": self.state_location,
            "state_generation": self.state_generation,
            "event_cursor": self.event_cursor.to_dict(),
            "latest_checkpoint_id": self.latest_checkpoint_id,
            "latest_bundle_id": self.latest_bundle_id,
            "workspace_id": self.workspace_id,
            "workspace_generation": self.workspace_generation,
            "workspace_snapshot_id": self.workspace_snapshot_id,
            "artifact_refs": list(self.artifact_refs),
            "evidence_refs": list(self.evidence_refs),
            "execution_epoch": self.execution_epoch,
            "fence_token": self.fence_token,
            "worker_id": self.worker_id,
            "lease_id": self.lease_id,
            "state_available": self.state_available,
            "bundle_available": self.bundle_available,
            "trusted": self.trusted,
            "issues": list(self.issues),
        }


@dataclass(frozen=True)
class TakeoverResult:
    task_id: str
    mode: TakeoverMode | str
    outcome: TakeoverOutcome | str
    decision_allowed: bool = False
    resumed_from: str = ""
    execution_epoch: int = 0
    fence_token: str = ""
    replayed_events: int = 0
    duration_ms: float = 0.0
    reason: str = ""
    checks: tuple[Mapping[str, object], ...] = ()
    location: DurableTaskLocation | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "task_id", str(self.task_id or ""))
        object.__setattr__(self, "mode", TakeoverMode(self.mode))
        object.__setattr__(self, "outcome", TakeoverOutcome(self.outcome))
        object.__setattr__(
            self, "decision_allowed", bool(self.decision_allowed))
        object.__setattr__(
            self, "resumed_from", str(self.resumed_from or ""))
        object.__setattr__(
            self, "execution_epoch", max(0, int(self.execution_epoch)))
        object.__setattr__(
            self, "fence_token", str(self.fence_token or ""))
        object.__setattr__(
            self, "replayed_events", max(0, int(self.replayed_events)))
        object.__setattr__(
            self, "duration_ms", max(0.0, float(self.duration_ms)))
        object.__setattr__(self, "reason", str(self.reason or ""))
        object.__setattr__(
            self,
            "checks",
            tuple(
                MappingProxyType(dict(item)) for item in self.checks
                if isinstance(item, Mapping)
            ),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "mode": TakeoverMode(self.mode).value,
            "outcome": TakeoverOutcome(self.outcome).value,
            "decision_allowed": self.decision_allowed,
            "resumed_from": self.resumed_from,
            "execution_epoch": self.execution_epoch,
            "fence_token": self.fence_token,
            "replayed_events": self.replayed_events,
            "duration_ms": self.duration_ms,
            "reason": self.reason,
            "checks": [dict(item) for item in self.checks],
            "location": (
                self.location.to_dict() if self.location is not None else None),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class DurableExecutionMetrics:
    task_id: str
    takeover_attempted: bool = False
    takeover_succeeded: bool = False
    takeover_duration_ms: float = 0.0
    stale_fence_rejections: int = 0
    lease_expirations: int = 0
    replayed_event_count: int = 0
    recovery_bundle_fallbacks: int = 0
    recovery_probe_failures: int = 0
    unknown_side_effect_blocks: int = 0
    state_cas_conflicts: int = 0
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "task_id", str(self.task_id or ""))
        object.__setattr__(
            self, "takeover_attempted", bool(self.takeover_attempted))
        object.__setattr__(
            self, "takeover_succeeded", bool(self.takeover_succeeded))
        for name in (
            "takeover_duration_ms",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        for name in (
            "stale_fence_rejections", "lease_expirations",
            "replayed_event_count", "recovery_bundle_fallbacks",
            "recovery_probe_failures", "unknown_side_effect_blocks",
            "state_cas_conflicts",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "takeover_attempted": self.takeover_attempted,
            "takeover_succeeded": self.takeover_succeeded,
            "takeover_duration_ms": self.takeover_duration_ms,
            "stale_fence_rejections": self.stale_fence_rejections,
            "lease_expirations": self.lease_expirations,
            "replayed_event_count": self.replayed_event_count,
            "recovery_bundle_fallbacks": self.recovery_bundle_fallbacks,
            "recovery_probe_failures": self.recovery_probe_failures,
            "unknown_side_effect_blocks": self.unknown_side_effect_blocks,
            "state_cas_conflicts": self.state_cas_conflicts,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }


__all__ = [
    "DurableExecutionMetrics",
    "DurableTaskLocation",
    "StateTemperature",
    "StateTierMigrationResult",
    "StateTierPolicy",
    "TakeoverMode",
    "TakeoverOutcome",
    "TakeoverResult",
]
