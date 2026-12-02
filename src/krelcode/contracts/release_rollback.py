"""Rollback orchestration evidence for tasks, effects and held budgets."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol

from .release_lifecycle import ReleaseRollbackPlan


class RollbackTaskMode(str, Enum):
    CANCEL = "cancel"
    PAUSE = "pause"
    DRAIN = "drain"


@dataclass(frozen=True)
class ReleasePropagationSummary:
    batch_id: str
    desired_release_id: str
    desired_release_hash: str
    confirmed_targets: tuple[str, ...] = ()
    pending_targets: tuple[str, ...] = ()
    failed_targets: tuple[str, ...] = ()
    observed_release_ids: tuple[str, ...] = ()
    complete: bool = False
    mixed: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "batch_id": self.batch_id,
            "desired_release_id": self.desired_release_id,
            "desired_release_hash": self.desired_release_hash,
            "confirmed_targets": list(self.confirmed_targets),
            "pending_targets": list(self.pending_targets),
            "failed_targets": list(self.failed_targets),
            "observed_release_ids": list(self.observed_release_ids),
            "complete": self.complete,
            "mixed": self.mixed,
        }


class RollbackPhaseStatus(str, Enum):
    COMPLETED = "completed"
    FAILED = "failed"
    UNKNOWN = "unknown"
    PENDING = "pending"


@dataclass(frozen=True)
class RollbackSideEffectSummary:
    committed: int = 0
    pending: int = 0
    unknown: int = 0
    compensation_failed: int = 0
    task_ids: tuple[str, ...] = ()

    @property
    def residual(self) -> bool:
        return bool(
            self.committed
            or self.pending
            or self.unknown
            or self.compensation_failed
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "committed": self.committed,
            "pending": self.pending,
            "unknown": self.unknown,
            "compensation_failed": self.compensation_failed,
            "residual": self.residual,
            "task_ids": list(self.task_ids),
        }


@dataclass(frozen=True)
class RollbackBudgetSummary:
    status: str = "unknown"
    reserved_count: int = 0
    unknown_hold_count: int = 0
    unknown_cost_usd: float = 0.0
    task_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", str(self.status or "unknown"))
        for name in ("reserved_count", "unknown_hold_count"):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(
            self, "unknown_cost_usd",
            max(0.0, float(self.unknown_cost_usd)))
        object.__setattr__(self, "task_ids", tuple(self.task_ids))

    @property
    def resolved(self) -> bool:
        return self.status == "settled" and self.unknown_hold_count == 0

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "resolved": self.resolved,
            "reserved_count": self.reserved_count,
            "unknown_hold_count": self.unknown_hold_count,
            "unknown_cost_usd": self.unknown_cost_usd,
            "task_ids": list(self.task_ids),
        }


@dataclass(frozen=True)
class ReleaseRollbackRuntimeSnapshot:
    batch_id: str
    affected_task_ids: tuple[str, ...] = ()
    cancelled_task_ids: tuple[str, ...] = ()
    paused_task_ids: tuple[str, ...] = ()
    running_task_ids: tuple[str, ...] = ()
    side_effects: RollbackSideEffectSummary = field(
        default_factory=RollbackSideEffectSummary)
    budget: RollbackBudgetSummary = field(
        default_factory=RollbackBudgetSummary)
    errors: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "batch_id", str(self.batch_id or "").strip())
        if not self.batch_id:
            raise ValueError(
                "ReleaseRollbackRuntimeSnapshot.batch_id 不能为空")
        for name in (
            "affected_task_ids",
            "cancelled_task_ids",
            "paused_task_ids",
            "running_task_ids",
            "errors",
        ):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip() for item in getattr(self, name)
                    if str(item).strip()
                )),
            )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "batch_id": self.batch_id,
            "affected_task_ids": list(self.affected_task_ids),
            "cancelled_task_ids": list(self.cancelled_task_ids),
            "paused_task_ids": list(self.paused_task_ids),
            "running_task_ids": list(self.running_task_ids),
            "side_effects": self.side_effects.to_dict(),
            "budget": self.budget.to_dict(),
            "errors": list(self.errors),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ReleaseRollbackReport:
    batch_id: str
    mode: RollbackTaskMode | str
    plan: ReleaseRollbackPlan
    runtime: ReleaseRollbackRuntimeSnapshot
    phases: Mapping[str, RollbackPhaseStatus | str]
    complete: bool
    residual_task_ids: tuple[str, ...] = ()
    target_ids_pending_confirmation: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", RollbackTaskMode(self.mode))
        object.__setattr__(
            self,
            "phases",
            MappingProxyType({
                str(key): RollbackPhaseStatus(value)
                for key, value in self.phases.items()
            }),
        )
        object.__setattr__(self, "complete", bool(self.complete))
        object.__setattr__(
            self,
            "residual_task_ids",
            tuple(dict.fromkeys(self.residual_task_ids)),
        )
        object.__setattr__(
            self,
            "target_ids_pending_confirmation",
            tuple(dict.fromkeys(self.target_ids_pending_confirmation)),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "batch_id": self.batch_id,
            "mode": RollbackTaskMode(self.mode).value,
            "plan": self.plan.to_dict(),
            "runtime": self.runtime.to_dict(),
            "phases": {
                key: RollbackPhaseStatus(value).value
                for key, value in self.phases.items()
            },
            "complete": self.complete,
            "residual_task_ids": list(self.residual_task_ids),
            "target_ids_pending_confirmation": list(
                self.target_ids_pending_confirmation),
            "metadata": dict(self.metadata),
        }


class ReleaseRollbackRuntimePort(Protocol):
    async def prepare_release_rollback(
        self,
        batch_id: str,
        *,
        mode: RollbackTaskMode | str,
    ) -> ReleaseRollbackRuntimeSnapshot: ...


__all__ = [
    "ReleaseRollbackReport",
    "ReleasePropagationSummary",
    "ReleaseRollbackRuntimePort",
    "ReleaseRollbackRuntimeSnapshot",
    "RollbackBudgetSummary",
    "RollbackPhaseStatus",
    "RollbackSideEffectSummary",
    "RollbackTaskMode",
]
