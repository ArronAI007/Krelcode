"""Unified capacity admission, readiness metrics and drain state."""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Mapping, Sequence

from krelcode.contracts.capacity import CapacityDecision, CapacityReasonCode, CapacityResourceSnapshot, CapacitySnapshot, BackpressureMode, BackpressureSnapshot, PrewarmPoolSpec, TaskReadyStage, TaskReadyTimeline, TaskSchedulingClass
from krelcode.contracts.concurrency import FairnessMetrics
from krelcode.contracts.recovery import (
    IncidentTransitionError,
    SystemIncidentMode,
    SystemIncidentSnapshot,
    incident_transition_allowed,
    system_incident_snapshot,
)


@dataclass(frozen=True)
class CapacityLimits:
    max_active_tasks: int = 2
    max_queued_tasks: int = 100
    max_ready_environments: int = 4
    max_subagents: int = 8
    max_mcp_connections: int = 32
    max_browser_sessions: int = 4
    max_shell_jobs: int = 16
    storage_pressure: float = 0.0
    control_plane_pressure: float = 0.0
    backpressure_queue_ratio: float = 0.8
    shed_low_priority_queue_ratio: float = 0.95
    backpressure_wait_p95_ms: int = 5_000
    backpressure_wait_p99_ms: int = 15_000
    minimum_completion_rate_per_second: float = 0.02
    completion_rate_window_seconds: float = 60.0

    def __post_init__(self) -> None:
        for name in (
            "max_active_tasks", "max_queued_tasks",
            "max_ready_environments", "max_subagents",
            "max_mcp_connections", "max_browser_sessions",
            "max_shell_jobs",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        for name in ("storage_pressure", "control_plane_pressure"):
            object.__setattr__(
                self,
                name,
                min(1.0, max(0.0, float(getattr(self, name)))),
            )
        for name in (
            "backpressure_queue_ratio",
            "shed_low_priority_queue_ratio",
        ):
            object.__setattr__(
                self,
                name,
                min(1.0, max(0.0, float(getattr(self, name)))),
            )
        for name in (
            "backpressure_wait_p95_ms",
            "backpressure_wait_p99_ms",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(
            self,
            "minimum_completion_rate_per_second",
            max(0.0, float(self.minimum_completion_rate_per_second)),
        )
        object.__setattr__(
            self,
            "completion_rate_window_seconds",
            max(1.0, float(self.completion_rate_window_seconds)),
        )


class LocalCapacityController:
    def __init__(
        self,
        limits: CapacityLimits | None = None,
    ) -> None:
        self.limits = limits or CapacityLimits()
        self._lock = threading.RLock()
        self._drain_state = "serving"
        self._incident_mode = SystemIncidentMode.NORMAL
        self._incident_reason = ""
        self._timelines: dict[str, TaskReadyTimeline] = {}
        self._admitted = 0
        self._rejected = 0
        self._completed = 0
        self._ttfu_samples: list[int] = []
        self._queue_samples: list[int] = []
        self._cold_start_samples: list[int] = []
        self._last_rejection: CapacityDecision | None = None
        self._storage_pressure = self.limits.storage_pressure
        self._completion_times: deque[float] = deque(maxlen=4096)

    @property
    def drain_state(self) -> str:
        with self._lock:
            return self._drain_state

    @property
    def storage_pressure(self) -> float:
        with self._lock:
            return self._storage_pressure

    @property
    def incident_mode(self) -> SystemIncidentMode:
        with self._lock:
            return self._incident_mode

    def incident_snapshot(self) -> SystemIncidentSnapshot:
        with self._lock:
            return system_incident_snapshot(
                self._incident_mode, self._incident_reason)

    def transition_incident(
        self,
        mode: SystemIncidentMode | str,
        *,
        reason: str = "",
    ) -> SystemIncidentSnapshot:
        target = SystemIncidentMode(mode)
        with self._lock:
            if not incident_transition_allowed(
                self._incident_mode, target
            ):
                raise IncidentTransitionError(
                    f"illegal incident transition: "
                    f"{self._incident_mode.value} -> {target.value}")
            self._incident_mode = target
            self._incident_reason = str(reason or "").strip()
            if target is SystemIncidentMode.DRAINING:
                self._drain_state = "draining"
            elif target in {
                SystemIncidentMode.MANUAL,
                SystemIncidentMode.RECOVERING,
                SystemIncidentMode.FAIL_CLOSED,
            }:
                self._drain_state = "closed"
            elif target in {
                SystemIncidentMode.NORMAL,
                SystemIncidentMode.DEGRADED,
            }:
                self._drain_state = "serving"
            return system_incident_snapshot(
                self._incident_mode, self._incident_reason)

    def begin_drain(self) -> None:
        with self._lock:
            if self._drain_state != "closed":
                self._drain_state = "draining"
                self._incident_mode = SystemIncidentMode.DRAINING
                self._incident_reason = (
                    self._incident_reason or "drain requested")

    def mark_closed(self) -> None:
        with self._lock:
            self._drain_state = "closed"
            self._incident_mode = SystemIncidentMode.FAIL_CLOSED
            self._incident_reason = (
                self._incident_reason or "runtime closed")

    def update_storage_pressure(self, pressure: float) -> None:
        with self._lock:
            self._storage_pressure = min(
                1.0, max(0.0, float(pressure)))

    def admit(
        self,
        *,
        task_id: str,
        active: int,
        queued: int,
        ready: int,
        submitted_at: float | None = None,
        scheduling_class: TaskSchedulingClass | str = (
            TaskSchedulingClass.NORMAL),
        queue_wait_p95_ms: float = 0.0,
        queue_wait_p99_ms: float = 0.0,
    ) -> CapacityDecision:
        with self._lock:
            incident = system_incident_snapshot(
                self._incident_mode, self._incident_reason)
            if not incident.allow_new_admissions:
                reason_code = (
                    CapacityReasonCode.DRAINING
                    if self._incident_mode is SystemIncidentMode.DRAINING
                    else CapacityReasonCode.CLOSED
                )
                return self._reject(
                    task_id,
                    reason_code,
                    "incident",
                    active,
                    queued,
                    ready,
                )
            if self._drain_state == "draining":
                return self._reject(
                    task_id,
                    CapacityReasonCode.DRAINING,
                    "drain",
                    active,
                    queued,
                    ready,
                )
            if self._drain_state == "closed":
                return self._reject(
                    task_id,
                    CapacityReasonCode.CLOSED,
                    "runtime",
                    active,
                    queued,
                    ready,
                )
            if self._storage_pressure >= 0.95:
                return self._reject(
                    task_id,
                    CapacityReasonCode.STORAGE_PRESSURE,
                    "storage",
                    active,
                    queued,
                    ready,
                )
            if self.limits.control_plane_pressure >= 0.95:
                return self._reject(
                    task_id,
                    CapacityReasonCode.CONTROL_PLANE_PRESSURE,
                    "control_plane",
                    active,
                    queued,
                    ready,
                )
            resolved_class = TaskSchedulingClass(scheduling_class)
            backpressure = self.backpressure_snapshot(
                task_queued=queued,
                queue_wait_p95_ms=queue_wait_p95_ms,
                queue_wait_p99_ms=queue_wait_p99_ms,
            )
            if (
                backpressure.mode is BackpressureMode.SHED_LOW_PRIORITY
                and resolved_class is TaskSchedulingClass.BACKGROUND
            ):
                return self._reject(
                    task_id,
                    CapacityReasonCode.BACKPRESSURE,
                    "backpressure",
                    active,
                    queued,
                    ready,
                )
            capacity = (
                self.limits.max_active_tasks
                + self.limits.max_queued_tasks
            )
            if active + queued >= capacity:
                return self._reject(
                    task_id,
                    CapacityReasonCode.ADMISSION_QUEUE_FULL,
                    "task_queue",
                    active,
                    queued,
                    ready,
                )
            self._admitted += 1
            self._timelines[task_id] = TaskReadyTimeline(
                task_id=task_id,
                stages={
                    TaskReadyStage.SUBMITTED.value: (
                        time.time()
                        if submitted_at is None else float(submitted_at)
                    ),
                },
            ).mark(
                TaskReadyStage.ADMITTED,
                at=time.time(),
            ).mark(
                TaskReadyStage.QUEUED)
            return CapacityDecision(
                decision_id="",
                allowed=True,
                reason_code=CapacityReasonCode.ALLOWED,
                task_id=task_id,
                queue_position=max(0, queued),
                active=active,
                queued=queued,
                ready=ready,
                limiting_resource="",
                metadata={
                    "scheduling_class": resolved_class.value,
                    "backpressure": backpressure.to_dict(),
                },
            )

    def record_stage(
        self,
        task_id: str,
        stage: TaskReadyStage | str,
        *,
        metadata: Mapping[str, object] | None = None,
    ) -> TaskReadyTimeline | None:
        with self._lock:
            current = self._timelines.get(task_id)
            if current is None:
                return None
            resolved = TaskReadyStage(stage).value
            updated = TaskReadyTimeline(
                task_id=current.task_id,
                stages={
                    **dict(current.stages),
                    resolved: time.time(),
                },
                metadata={
                    **dict(current.metadata),
                    **dict(metadata or {}),
                },
            )
            self._timelines[task_id] = updated
            return updated

    def timeline(self, task_id: str) -> TaskReadyTimeline | None:
        with self._lock:
            return self._timelines.get(task_id)

    def task_terminal(self, task_id: str) -> None:
        with self._lock:
            timeline = self._timelines.get(task_id)
            if timeline is not None:
                if timeline.ttfu_ms:
                    self._ttfu_samples.append(timeline.ttfu_ms)
                if timeline.queue_wait_ms:
                    self._queue_samples.append(timeline.queue_wait_ms)
                if timeline.cold_start_ms:
                    self._cold_start_samples.append(timeline.cold_start_ms)
            self._completed += 1
            self._completion_times.append(time.time())

    def recommend_target(
        self,
        spec: PrewarmPoolSpec,
        *,
        queue_depth: int,
        warm_hit_rate: float,
        creation_failure_rate: float,
        storage_pressure: float = 0.0,
        image_pull_ms: float = 0.0,
    ) -> int:
        return spec.target_ready(
            queue_depth=queue_depth,
            p95_wait_ms=self.p95(self._queue_samples),
            warm_hit_rate=warm_hit_rate,
            creation_failure_rate=creation_failure_rate,
            storage_pressure=storage_pressure,
            image_pull_ms=image_pull_ms,
        )

    def snapshot(
        self,
        *,
        task_active: int,
        task_queued: int,
        environment_ready: int,
        oldest_queue_wait_ms: int = 0,
        per_template_ready: Mapping[str, int] | None = None,
        extra_resources: Sequence[CapacityResourceSnapshot] = (),
        env_metrics: Mapping[str, float] | None = None,
        fairness: Sequence[FairnessMetrics] = (),
    ) -> CapacitySnapshot:
        with self._lock:
            metrics = {
                "queue_rejection_rate": (
                    self._rejected / (self._admitted + self._rejected)
                    if self._admitted + self._rejected else 0.0
                ),
                "ttfu_p50_ms": float(self.p50(self._ttfu_samples)),
                "ttfu_p95_ms": float(self.p95(self._ttfu_samples)),
                "queue_wait_p50_ms": float(self.p50(self._queue_samples)),
                "queue_wait_p95_ms": float(self.p95(self._queue_samples)),
                "queue_wait_p99_ms": float(self.p99(self._queue_samples)),
                "completion_rate_per_second": (
                    self.completion_rate_per_second()),
                "cold_start_p95_ms": float(
                    self.p95(self._cold_start_samples)),
                **dict(env_metrics or {}),
            }
            resources = [
                CapacityResourceSnapshot(
                    name="tasks",
                    active=task_active,
                    queued=task_queued,
                    ready=0,
                    limit=(
                        self.limits.max_active_tasks
                        + self.limits.max_queued_tasks
                    ),
                    saturation=_ratio(
                        task_active + task_queued,
                        self.limits.max_active_tasks
                        + self.limits.max_queued_tasks,
                    ),
                ),
                CapacityResourceSnapshot(
                    name="environments",
                    ready=environment_ready,
                    limit=self.limits.max_ready_environments,
                    saturation=_ratio(
                        environment_ready,
                        self.limits.max_ready_environments,
                    ),
                ),
                CapacityResourceSnapshot(
                    name="storage",
                    ready=0,
                    limit=100,
                    saturation=self._storage_pressure,
                ),
                *extra_resources,
            ]
            metrics["capacity_saturation_ratio"] = max(
                (item.saturation for item in resources), default=0.0)
            bottlenecks = tuple(
                item.name for item in resources
                if item.saturation >= 0.9
            )
            return CapacitySnapshot(
                snapshot_id="",
                resources=tuple(resources),
                drain_state=self._drain_state,
                oldest_queue_wait_ms=max(
                    int(oldest_queue_wait_ms),
                    self.p95(self._queue_samples),
                ),
                metrics=metrics,
                per_template_ready=dict(per_template_ready or {}),
                fairness=tuple(fairness),
                backpressure=self.backpressure_snapshot(
                    task_queued=task_queued,
                    queue_wait_p95_ms=float(
                        self.p95(self._queue_samples)),
                    queue_wait_p99_ms=float(
                        self.p99(self._queue_samples)),
                ),
                bottlenecks=bottlenecks,
                incident_mode=self._incident_mode.value,
                incident_reason=self._incident_reason,
            )

    def completion_rate_per_second(self) -> float:
        with self._lock:
            cutoff = time.time() - self.limits.completion_rate_window_seconds
            recent = [
                item for item in self._completion_times if item >= cutoff
            ]
            return len(recent) / (
                self.limits.completion_rate_window_seconds)

    def backpressure_snapshot(
        self,
        *,
        task_queued: int,
        queue_wait_p95_ms: float,
        queue_wait_p99_ms: float,
    ) -> BackpressureSnapshot:
        with self._lock:
            queue_depth = max(0, int(task_queued))
            limit = max(1, self.limits.max_queued_tasks)
            queue_ratio = min(1.0, queue_depth / limit)
            completion_rate = self.completion_rate_per_second()
            stalled = (
                queue_depth > 0
                and self._completed > 0
                and completion_rate
                < self.limits.minimum_completion_rate_per_second
            )
            if (
                queue_ratio >= self.limits.shed_low_priority_queue_ratio
                and (
                    queue_wait_p99_ms
                    >= self.limits.backpressure_wait_p99_ms
                    or stalled
                )
            ):
                return BackpressureSnapshot(
                    mode=BackpressureMode.SHED_LOW_PRIORITY,
                    queue_depth=queue_depth,
                    queue_wait_p95_ms=queue_wait_p95_ms,
                    queue_wait_p99_ms=queue_wait_p99_ms,
                    completion_rate_per_second=completion_rate,
                    reason="queue and completion pressure require low-priority shedding",
                )
            if (
                queue_ratio >= self.limits.backpressure_queue_ratio
                or queue_wait_p95_ms
                >= self.limits.backpressure_wait_p95_ms
                or queue_wait_p99_ms
                >= self.limits.backpressure_wait_p99_ms
                or stalled
            ):
                return BackpressureSnapshot(
                    mode=BackpressureMode.CONSTRAINED,
                    queue_depth=queue_depth,
                    queue_wait_p95_ms=queue_wait_p95_ms,
                    queue_wait_p99_ms=queue_wait_p99_ms,
                    completion_rate_per_second=completion_rate,
                    reason="queue depth, wait latency or completion rate is constrained",
                )
            return BackpressureSnapshot(
                mode=BackpressureMode.NORMAL,
                queue_depth=queue_depth,
                queue_wait_p95_ms=queue_wait_p95_ms,
                queue_wait_p99_ms=queue_wait_p99_ms,
                completion_rate_per_second=completion_rate,
            )

    def _reject(
        self,
        task_id: str,
        reason: CapacityReasonCode,
        limiting_resource: str,
        active: int,
        queued: int,
        ready: int,
    ) -> CapacityDecision:
        self._rejected += 1
        decision = CapacityDecision(
            decision_id="",
            allowed=False,
            reason_code=reason,
            task_id=task_id,
            queue_position=queued,
            retry_after_seconds=1.0,
            active=active,
            queued=queued,
            ready=ready,
            limiting_resource=limiting_resource,
        )
        self._last_rejection = decision
        return decision

    @staticmethod
    def p50(values: Sequence[int]) -> int:
        if not values:
            return 0
        ordered = sorted(values)
        return ordered[(len(ordered) - 1) // 2]

    @staticmethod
    def p95(values: Sequence[int]) -> int:
        if not values:
            return 0
        ordered = sorted(values)
        index = min(
            len(ordered) - 1,
            max(0, int(round((len(ordered) - 1) * 0.95))),
        )
        return ordered[index]

    @staticmethod
    def p99(values: Sequence[int]) -> int:
        if not values:
            return 0
        ordered = sorted(values)
        index = min(
            len(ordered) - 1,
            max(0, int(round((len(ordered) - 1) * 0.99))),
        )
        return ordered[index]


def _ratio(value: int, limit: int) -> float:
    return min(1.0, max(0.0, value / limit)) if limit else 0.0


__all__ = ["CapacityLimits", "LocalCapacityController"]
