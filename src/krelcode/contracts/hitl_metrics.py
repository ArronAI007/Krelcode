"""Human-in-the-loop resource and latency metrics."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping


@dataclass(frozen=True)
class HITLMetricsSnapshot:
    pending_waits: int = 0
    resolved_waits: int = 0
    wait_latency_p50_ms: float = 0.0
    wait_latency_p95_ms: float = 0.0
    wait_latency_p99_ms: float = 0.0
    approval_latency_p50_ms: float = 0.0
    approval_latency_p95_ms: float = 0.0
    approval_latency_p99_ms: float = 0.0
    environment_retained_seconds: float = 0.0
    environment_released_ratio: float = 0.0
    suspend_failures: int = 0
    suspend_failure_rate: float = 0.0
    restore_failures: int = 0
    restore_failure_rate: float = 0.0
    resume_failures: int = 0
    resume_failure_rate: float = 0.0
    approval_resume_failures: int = 0
    approval_resume_failure_rate: float = 0.0
    workflow_wait_ratio: float = 0.0
    live_processes: int = 0
    live_environments: int = 0
    live_connections: int = 0
    live_background_tasks: int = 0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "pending_waits",
            "resolved_waits",
            "suspend_failures",
            "restore_failures",
            "resume_failures",
            "approval_resume_failures",
            "live_processes",
            "live_environments",
            "live_connections",
            "live_background_tasks",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        for name in (
            "wait_latency_p50_ms",
            "wait_latency_p95_ms",
            "wait_latency_p99_ms",
            "approval_latency_p50_ms",
            "approval_latency_p95_ms",
            "approval_latency_p99_ms",
            "environment_retained_seconds",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self,
            "environment_released_ratio",
            min(1.0, max(
                0.0, float(self.environment_released_ratio))),
        )
        for name in (
            "suspend_failure_rate",
            "restore_failure_rate",
            "resume_failure_rate",
            "approval_resume_failure_rate",
        ):
            object.__setattr__(
                self, name, min(1.0, max(0.0, float(
                    getattr(self, name)))))
        object.__setattr__(
            self,
            "workflow_wait_ratio",
            min(1.0, max(0.0, float(self.workflow_wait_ratio))),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "pending_waits": self.pending_waits,
            "resolved_waits": self.resolved_waits,
            "wait_latency_p50_ms": self.wait_latency_p50_ms,
            "wait_latency_p95_ms": self.wait_latency_p95_ms,
            "wait_latency_p99_ms": self.wait_latency_p99_ms,
            "approval_latency_p50_ms": self.approval_latency_p50_ms,
            "approval_latency_p95_ms": self.approval_latency_p95_ms,
            "approval_latency_p99_ms": self.approval_latency_p99_ms,
            "environment_retained_seconds": (
                self.environment_retained_seconds),
            "environment_released_ratio": (
                self.environment_released_ratio),
            "suspend_failures": self.suspend_failures,
            "suspend_failure_rate": self.suspend_failure_rate,
            "restore_failures": self.restore_failures,
            "restore_failure_rate": self.restore_failure_rate,
            "resume_failures": self.resume_failures,
            "resume_failure_rate": self.resume_failure_rate,
            "approval_resume_failures": self.approval_resume_failures,
            "approval_resume_failure_rate": (
                self.approval_resume_failure_rate),
            "workflow_wait_ratio": self.workflow_wait_ratio,
            "live_processes": self.live_processes,
            "live_environments": self.live_environments,
            "live_connections": self.live_connections,
            "live_background_tasks": self.live_background_tasks,
            "metadata": dict(self.metadata),
        }


__all__ = ["HITLMetricsSnapshot"]
