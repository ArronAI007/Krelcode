"""Separate Gateway admission and Runtime execution concurrency metrics."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping


@dataclass(frozen=True)
class FairnessMetrics:
    tenant_id: str = ""
    project_id: str = ""
    agent_id: str = ""
    task_type: str = ""
    active_slots: int = 0
    queued_tasks: int = 0
    wait_samples: int = 0
    queue_wait_p95_ms: float = 0.0
    queue_wait_p99_ms: float = 0.0

    def __post_init__(self) -> None:
        for name in ("tenant_id", "project_id", "agent_id", "task_type"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        for name in (
            "active_slots", "queued_tasks", "wait_samples",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        for name in ("queue_wait_p95_ms", "queue_wait_p99_ms"):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))

    def to_dict(self) -> dict[str, object]:
        return {
            "tenant_id": self.tenant_id,
            "project_id": self.project_id,
            "agent_id": self.agent_id,
            "task_type": self.task_type,
            "active_slots": self.active_slots,
            "queued_tasks": self.queued_tasks,
            "wait_samples": self.wait_samples,
            "queue_wait_p95_ms": self.queue_wait_p95_ms,
            "queue_wait_p99_ms": self.queue_wait_p99_ms,
        }


@dataclass(frozen=True)
class ConcurrencySnapshot:
    gateway_inflight_requests: int = 0
    runtime_queued_tasks: int = 0
    runtime_active_leases: int = 0
    fairness: tuple[FairnessMetrics, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "gateway_inflight_requests",
            "runtime_queued_tasks",
            "runtime_active_leases",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(self, "fairness", tuple(self.fairness))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "gateway_inflight_requests": self.gateway_inflight_requests,
            "runtime_queued_tasks": self.runtime_queued_tasks,
            "runtime_active_leases": self.runtime_active_leases,
            "fairness": [item.to_dict() for item in self.fairness],
            "metadata": dict(self.metadata),
        }


__all__ = ["ConcurrencySnapshot", "FairnessMetrics"]
