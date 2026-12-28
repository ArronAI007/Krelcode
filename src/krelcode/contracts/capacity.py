"""Capacity admission, readiness timelines and prewarm pool contracts."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Sequence

from .architecture import (
    ComponentRole,
    ControlDecision,
    ControlDecisionValue,
    ExecutionPlane,
)
from .concurrency import FairnessMetrics
from .runtime_task import TaskPriority


class TaskReadyStage(str, Enum):
    SUBMITTED = "submitted"
    ADMITTED = "admitted"
    QUEUED = "queued"
    DEQUEUED = "dequeued"
    ENVIRONMENT_REQUESTED = "environment_requested"
    ENVIRONMENT_ALLOCATED = "environment_allocated"
    COLD_START_COMPLETED = "cold_start_completed"
    WORKSPACE_READY = "workspace_ready"
    DEPENDENCIES_READY = "dependencies_ready"
    SERVICES_READY = "services_ready"
    CREDENTIALS_READY = "credentials_ready"
    COMMAND_CHANNEL_READY = "command_channel_ready"
    FIRST_TOOL_EXECUTABLE = "first_tool_executable"


class CapacityClass(str, Enum):
    """任务身份（决定它受哪个并发槽约束）。

    只认任务自身身份（``metadata["subagent"]``），**不得**用调度类或父任务 id 推断：
    子代理当前落在 BACKGROUND 调度类，但那是调度语义，不是身份。
    """

    USER_TASK = "user_task"
    SUBAGENT = "subagent"


def capacity_class_for(metadata: Mapping[str, object] | None) -> CapacityClass:
    """由任务元数据判定类别（纯函数）。"""
    if isinstance(metadata, Mapping) and metadata.get("subagent") is True:
        return CapacityClass.SUBAGENT
    return CapacityClass.USER_TASK


class TaskSchedulingClass(str, Enum):
    INTERACTIVE = "interactive"
    NORMAL = "normal"
    BACKGROUND = "background"


def resolve_scheduling_class(
    priority: TaskPriority | str = TaskPriority.NORMAL,
    *,
    metadata: Mapping[str, object] | None = None,
    parent_task_id: str = "",
) -> TaskSchedulingClass:
    """Deterministically derive scheduling class from task priority metadata."""
    if isinstance(metadata, Mapping):
        raw = str(metadata.get("scheduling_class") or "").strip()
        if raw:
            try:
                return TaskSchedulingClass(raw)
            except ValueError:
                pass
    resolved = TaskPriority(priority)
    if resolved in {TaskPriority.URGENT, TaskPriority.HIGH}:
        return TaskSchedulingClass.INTERACTIVE
    if resolved is TaskPriority.LOW:
        return TaskSchedulingClass.BACKGROUND
    if isinstance(metadata, Mapping):
        if "task_submission" in metadata:
            return TaskSchedulingClass.NORMAL
        if bool(metadata.get("interactive", False)):
            return TaskSchedulingClass.INTERACTIVE
    if parent_task_id:
        return TaskSchedulingClass.BACKGROUND
    return TaskSchedulingClass.NORMAL


class BackpressureMode(str, Enum):
    NORMAL = "normal"
    CONSTRAINED = "constrained"
    SHED_LOW_PRIORITY = "shed_low_priority"


@dataclass(frozen=True)
class BackpressureSnapshot:
    mode: BackpressureMode | str
    queue_depth: int = 0
    queue_wait_p95_ms: float = 0.0
    queue_wait_p99_ms: float = 0.0
    completion_rate_per_second: float = 0.0
    reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", BackpressureMode(self.mode))
        object.__setattr__(
            self, "queue_depth", max(0, int(self.queue_depth)))
        object.__setattr__(
            self,
            "queue_wait_p95_ms",
            max(0.0, float(self.queue_wait_p95_ms)),
        )
        object.__setattr__(
            self,
            "queue_wait_p99_ms",
            max(0.0, float(self.queue_wait_p99_ms)),
        )
        object.__setattr__(
            self,
            "completion_rate_per_second",
            max(0.0, float(self.completion_rate_per_second)),
        )
        object.__setattr__(self, "reason", str(self.reason or ""))

    def to_dict(self) -> dict[str, object]:
        return {
            "mode": BackpressureMode(self.mode).value,
            "queue_depth": self.queue_depth,
            "queue_wait_p95_ms": self.queue_wait_p95_ms,
            "queue_wait_p99_ms": self.queue_wait_p99_ms,
            "completion_rate_per_second": self.completion_rate_per_second,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class TaskReadyTimeline:
    task_id: str
    stages: Mapping[str, float] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "task_id", str(self.task_id or "").strip())
        if not self.task_id:
            raise ValueError("TaskReadyTimeline.task_id 不能为空")
        normalized: dict[str, float] = {}
        for key, value in self.stages.items():
            try:
                stage = TaskReadyStage(str(key)).value
                timestamp = max(0.0, float(value))
            except (TypeError, ValueError):
                continue
            normalized[stage] = timestamp
        object.__setattr__(
            self, "stages", MappingProxyType(normalized))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def mark(
        self,
        stage: TaskReadyStage | str,
        *,
        at: float | None = None,
        **metadata: object,
    ) -> "TaskReadyTimeline":
        resolved = TaskReadyStage(stage).value
        timestamp = time.time() if at is None else float(at)
        stages = dict(self.stages)
        stages.setdefault(resolved, max(0.0, timestamp))
        return TaskReadyTimeline(
            task_id=self.task_id,
            stages=stages,
            metadata={**dict(self.metadata), **metadata},
        )

    def elapsed_ms(
        self,
        start: TaskReadyStage | str,
        end: TaskReadyStage | str,
    ) -> int:
        first = self.stages.get(TaskReadyStage(start).value)
        last = self.stages.get(TaskReadyStage(end).value)
        if first is None or last is None or last < first:
            return 0
        return max(0, int((last - first) * 1000))

    @property
    def ttfu_ms(self) -> int:
        return self.elapsed_ms(
            TaskReadyStage.SUBMITTED,
            TaskReadyStage.FIRST_TOOL_EXECUTABLE,
        )

    @property
    def queue_wait_ms(self) -> int:
        return self.elapsed_ms(
            TaskReadyStage.SUBMITTED,
            TaskReadyStage.DEQUEUED,
        )

    @property
    def cold_start_ms(self) -> int:
        return self.elapsed_ms(
            TaskReadyStage.ENVIRONMENT_REQUESTED,
            TaskReadyStage.COLD_START_COMPLETED,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "stages": dict(self.stages),
            "ttfu_ms": self.ttfu_ms,
            "queue_wait_ms": self.queue_wait_ms,
            "cold_start_ms": self.cold_start_ms,
            "metadata": dict(self.metadata),
        }

class CapacityReasonCode(str, Enum):
    ALLOWED = "allowed"
    ADMISSION_QUEUE_FULL = "admission_queue_full"
    TASK_CONCURRENCY_FULL = "task_concurrency_full"
    ENVIRONMENT_CAPACITY_FULL = "environment_capacity_full"
    TENANT_QUOTA_EXHAUSTED = "tenant_quota_exhausted"
    STORAGE_PRESSURE = "storage_pressure"
    CONTROL_PLANE_PRESSURE = "control_plane_pressure"
    BACKPRESSURE = "backpressure"
    DRAINING = "draining"
    CLOSED = "closed"


@dataclass(frozen=True)
class CapacityDecision:
    decision_id: str
    allowed: bool
    reason_code: CapacityReasonCode | str
    task_id: str = ""
    tenant_id: str = ""
    queue_position: int = 0
    retry_after_seconds: float = 0.0
    active: int = 0
    queued: int = 0
    ready: int = 0
    tenant_quota_remaining: int | None = None
    limiting_resource: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "decision_id",
            str(self.decision_id or f"cap-{uuid.uuid4().hex[:16]}").strip(),
        )
        object.__setattr__(self, "allowed", bool(self.allowed))
        object.__setattr__(
            self, "reason_code", CapacityReasonCode(self.reason_code))
        for name in ("task_id", "tenant_id", "limiting_resource"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        for name in ("active", "queued", "ready"):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(
            self, "queue_position", max(0, int(self.queue_position)))
        object.__setattr__(
            self,
            "retry_after_seconds",
            max(0.0, float(self.retry_after_seconds)),
        )
        if self.tenant_quota_remaining is not None:
            object.__setattr__(
                self,
                "tenant_quota_remaining",
                max(0, int(self.tenant_quota_remaining)),
            )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "decision_id": self.decision_id,
            "allowed": self.allowed,
            "reason_code": CapacityReasonCode(self.reason_code).value,
            "task_id": self.task_id,
            "tenant_id": self.tenant_id,
            "queue_position": self.queue_position,
            "retry_after_seconds": self.retry_after_seconds,
            "active": self.active,
            "queued": self.queued,
            "ready": self.ready,
            "tenant_quota_remaining": self.tenant_quota_remaining,
            "limiting_resource": self.limiting_resource,
            "metadata": dict(self.metadata),
            "control_decision": self.as_control_decision().to_dict(),
        }

    def as_control_decision(self) -> ControlDecision:
        return ControlDecision(
            decision_id=self.decision_id,
            plane=ExecutionPlane.CONTROL,
            component=(
                ComponentRole.AGENT_RUNTIME
                if self.limiting_resource in {
                    "runtime", "task_queue", "tenant_quota",
                }
                else ComponentRole.POLICY
            ),
            subject=self.tenant_id or self.task_id,
            action="task.admit",
            decision=(
                ControlDecisionValue.ALLOW
                if self.allowed else ControlDecisionValue.DENY
            ),
            reason_code=CapacityReasonCode(self.reason_code).value,
            quota_snapshot={
                "active": self.active,
                "queued": self.queued,
                "ready": self.ready,
                "tenant_quota_remaining": self.tenant_quota_remaining,
            },
            evidence={
                "limiting_resource": self.limiting_resource,
                "retry_after_seconds": self.retry_after_seconds,
            },
            metadata={
                "queue_position": self.queue_position,
                **dict(self.metadata),
            },
        )


@dataclass(frozen=True)
class PrewarmPoolSpec:
    template_id: str
    version: str
    digest: str
    contract_digest: str
    min_ready: int = 0
    max_ready: int = 2
    idle_ttl: float = 300.0
    target_utilization: float = 0.7
    replenish_interval: float = 15.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "template_id", "version", "digest", "contract_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not all((
            self.template_id, self.version, self.digest,
            self.contract_digest,
        )):
            raise ValueError("PrewarmPoolSpec 缺少 Template/Digest 绑定")
        object.__setattr__(
            self, "min_ready", max(0, int(self.min_ready)))
        object.__setattr__(
            self, "max_ready", max(self.min_ready, int(self.max_ready)))
        object.__setattr__(
            self, "idle_ttl", max(1.0, float(self.idle_ttl)))
        object.__setattr__(
            self,
            "target_utilization",
            min(1.0, max(0.01, float(self.target_utilization))),
        )
        object.__setattr__(
            self,
            "replenish_interval",
            max(0.1, float(self.replenish_interval)),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def key(self) -> str:
        return (
            f"{self.template_id}@{self.version}:"
            f"{self.digest}:{self.contract_digest}"
        )

    def target_ready(
        self,
        *,
        queue_depth: int,
        p95_wait_ms: float,
        warm_hit_rate: float,
        creation_failure_rate: float,
        storage_pressure: float = 0.0,
        image_pull_ms: float = 0.0,
    ) -> int:
        demand = max(0, int(queue_depth))
        latency_pressure = 1 if p95_wait_ms > 2_000 else 0
        miss_pressure = 1 if warm_hit_rate < self.target_utilization else 0
        failure_penalty = (
            1 if creation_failure_rate > 0.25 else 0
        )
        storage_penalty = 1 if storage_pressure > 0.8 else 0
        image_pull_bonus = 1 if image_pull_ms > 5_000 else 0
        target = (
            self.min_ready
            + demand
            + latency_pressure
            + miss_pressure
            + image_pull_bonus
            - failure_penalty
            - storage_penalty
        )
        return min(self.max_ready, max(self.min_ready, target))

    def to_dict(self) -> dict[str, object]:
        return {
            "template_id": self.template_id,
            "version": self.version,
            "digest": self.digest,
            "contract_digest": self.contract_digest,
            "min_ready": self.min_ready,
            "max_ready": self.max_ready,
            "idle_ttl": self.idle_ttl,
            "target_utilization": self.target_utilization,
            "replenish_interval": self.replenish_interval,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class CapacityResourceSnapshot:
    name: str
    active: int = 0
    queued: int = 0
    ready: int = 0
    limit: int = 0
    saturation: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", str(self.name or "").strip())
        for name in ("active", "queued", "ready", "limit"):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(
            self,
            "saturation",
            min(1.0, max(0.0, float(self.saturation))),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "active": self.active,
            "queued": self.queued,
            "ready": self.ready,
            "limit": self.limit,
            "saturation": self.saturation,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class CapacitySnapshot:
    snapshot_id: str
    resources: tuple[CapacityResourceSnapshot, ...] = ()
    drain_state: str = "serving"
    oldest_queue_wait_ms: int = 0
    metrics: Mapping[str, float] = field(default_factory=dict)
    per_template_ready: Mapping[str, int] = field(default_factory=dict)
    tenant_reservations: Mapping[str, int] = field(default_factory=dict)
    bottlenecks: tuple[str, ...] = ()
    fairness: tuple[FairnessMetrics, ...] = ()
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)
    backpressure: BackpressureSnapshot | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "snapshot_id",
            str(
                self.snapshot_id
                or f"capacity-{uuid.uuid4().hex[:16]}"
            ).strip(),
        )
        object.__setattr__(self, "resources", tuple(self.resources))
        object.__setattr__(
            self, "drain_state", str(self.drain_state or "serving"))
        object.__setattr__(
            self,
            "oldest_queue_wait_ms",
            max(0, int(self.oldest_queue_wait_ms)),
        )
        object.__setattr__(
            self,
            "metrics",
            MappingProxyType({
                str(key): max(0.0, float(value))
                for key, value in self.metrics.items()
            }),
        )
        object.__setattr__(
            self,
            "per_template_ready",
            MappingProxyType({
                str(key): max(0, int(value))
                for key, value in self.per_template_ready.items()
            }),
        )
        object.__setattr__(
            self,
            "tenant_reservations",
            MappingProxyType({
                str(key): max(0, int(value))
                for key, value in self.tenant_reservations.items()
            }),
        )
        object.__setattr__(
            self,
            "bottlenecks",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.bottlenecks
                if str(item).strip()
            )),
        )
        object.__setattr__(self, "fairness", tuple(self.fairness))
        if (
            self.backpressure is not None
            and not isinstance(self.backpressure, BackpressureSnapshot)
        ):
            raise TypeError(
                "CapacitySnapshot.backpressure 必须是 BackpressureSnapshot")
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "snapshot_id": self.snapshot_id,
            "resources": [item.to_dict() for item in self.resources],
            "drain_state": self.drain_state,
            "oldest_queue_wait_ms": self.oldest_queue_wait_ms,
            "metrics": dict(self.metrics),
            "per_template_ready": dict(self.per_template_ready),
            "tenant_reservations": dict(self.tenant_reservations),
            "bottlenecks": list(self.bottlenecks),
            "fairness": [item.to_dict() for item in self.fairness],
            "backpressure": (
                self.backpressure.to_dict()
                if self.backpressure is not None else None),
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, Sequence) and not isinstance(
        value, (bytes, bytearray)
    ):
        values = value
    else:
        values = ()
    return tuple(dict.fromkeys(
        text for item in values if (text := str(item).strip())))


__all__ = [
    "resolve_scheduling_class",
    "BackpressureMode",
    "BackpressureSnapshot",
    "CapacityDecision",
    "CapacityReasonCode",
    "CapacityResourceSnapshot",
    "CapacitySnapshot",
    "PrewarmPoolSpec",
    "TaskReadyStage",
    "TaskSchedulingClass",
    "TaskReadyTimeline",
]
