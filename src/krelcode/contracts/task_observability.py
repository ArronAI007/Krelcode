"""Read-only Task execution and cost projections across Gateway and Runtime."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol

from krelcode.contracts.gateway_request import GatewayCorrelation
from .attribution import AttributionStatus
from krelcode.contracts.runtime_state import RuntimeTaskState


@dataclass(frozen=True)
class TaskRuntimeObservation:
    correlation: GatewayCorrelation
    state: RuntimeTaskState
    events: tuple[Mapping[str, object], ...] = ()
    observed_at: float = 0.0

    def __post_init__(self) -> None:
        task_id = str(self.correlation.task_id or "").strip()
        correlated_runtime_execution_id = str(
            self.correlation.execution_id or "").strip()
        if not task_id and not correlated_runtime_execution_id:
            raise ValueError(
                "TaskRuntimeObservation 需要 "
                "business_task_id 或 runtime_execution_id")
        runtime_execution_id = (
            correlated_runtime_execution_id
            or str(
                self.state.runtime_execution_id
                or self.state.task_id
                or ""
            ).strip()
        )
        if (
            task_id
            and self.state.business_task_id
            and task_id != self.state.business_task_id
        ):
            raise ValueError(
                "TaskRuntimeObservation business_task_id 不一致")
        if (
            runtime_execution_id
            and runtime_execution_id != (
                self.state.runtime_execution_id or self.state.task_id)
        ):
            raise ValueError(
                "TaskRuntimeObservation runtime_execution_id 不一致")
        object.__setattr__(
            self,
            "events",
            tuple(
                MappingProxyType(dict(item)) for item in self.events
                if isinstance(item, Mapping)
            ),
        )
        object.__setattr__(
            self, "observed_at", max(0.0, float(self.observed_at)))


@dataclass(frozen=True)
class TaskRuntimeMetrics:
    tasks_linked: int = 0
    active_tasks: int = 0
    queued_tasks: int = 0
    waiting_tasks: int = 0
    paused_tasks: int = 0
    retrying_tasks: int = 0
    completed_tasks: int = 0
    failed_tasks: int = 0
    active_leases: int = 0
    expired_leases: int = 0
    recovering_tasks: int = 0
    tasks_with_retries: int = 0
    total_attempts: int = 0
    waiting_transitions: int = 0
    retry_transitions: int = 0
    loop_phase_events: int = 0
    tool_calls_started: int = 0
    run_starts: int = 0
    long_waiting_tasks: int = 0
    current_wait_seconds_total: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "tasks_linked",
            "active_tasks",
            "queued_tasks",
            "waiting_tasks",
            "paused_tasks",
            "retrying_tasks",
            "completed_tasks",
            "failed_tasks",
            "active_leases",
            "expired_leases",
            "recovering_tasks",
            "tasks_with_retries",
            "total_attempts",
            "waiting_transitions",
            "retry_transitions",
            "loop_phase_events",
            "tool_calls_started",
            "run_starts",
            "long_waiting_tasks",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(
            self,
            "current_wait_seconds_total",
            max(0.0, float(self.current_wait_seconds_total)),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "tasks_linked": self.tasks_linked,
            "active_tasks": self.active_tasks,
            "queued_tasks": self.queued_tasks,
            "waiting_tasks": self.waiting_tasks,
            "paused_tasks": self.paused_tasks,
            "retrying_tasks": self.retrying_tasks,
            "completed_tasks": self.completed_tasks,
            "failed_tasks": self.failed_tasks,
            "active_leases": self.active_leases,
            "expired_leases": self.expired_leases,
            "recovering_tasks": self.recovering_tasks,
            "tasks_with_retries": self.tasks_with_retries,
            "total_attempts": self.total_attempts,
            "waiting_transitions": self.waiting_transitions,
            "retry_transitions": self.retry_transitions,
            "loop_phase_events": self.loop_phase_events,
            "tool_calls_started": self.tool_calls_started,
            "run_starts": self.run_starts,
            "long_waiting_tasks": self.long_waiting_tasks,
            "current_wait_seconds_total": self.current_wait_seconds_total,
            "metadata": dict(self.metadata),
        }


class TaskCostComponent(str, Enum):
    MODEL = "model"
    MCP = "mcp"
    TOOL = "tool"
    ENVIRONMENT = "environment"


class TaskCostSummaryComponent(str, Enum):
    MODEL = "model"
    MCP = "mcp"
    TOOL = "tool"
    ENVIRONMENT = "environment"
    STORAGE = "storage"
    INDEX = "index"
    NETWORK = "network"
    HUMAN_REVIEW = "human_review"
    COMPENSATION = "compensation"
    RETRY = "retry"


@dataclass(frozen=True)
class TaskCostEntry:
    task_id: str
    component: TaskCostComponent | str
    source_id: str
    business_task_id: str = ""
    runtime_execution_id: str = ""
    attribution_status: AttributionStatus | str = (
        AttributionStatus.UNATTRIBUTED)
    cost_usd: float = 0.0
    usage_known: bool = True
    execution_completed: bool = True
    occurred_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        runtime_execution_id = str(
            self.runtime_execution_id or "").strip()
        business_task_id = str(
            self.business_task_id
            or (self.task_id if not runtime_execution_id else "")
            or ""
        ).strip()
        if not self.task_id and business_task_id:
            object.__setattr__(self, "task_id", business_task_id)
        object.__setattr__(
            self, "task_id", str(self.task_id or "").strip())
        if not self.task_id and not runtime_execution_id:
            raise ValueError(
                "TaskCostEntry 需要 business_task_id 或 "
                "runtime_execution_id")
        object.__setattr__(
            self, "business_task_id", business_task_id)
        object.__setattr__(
            self, "runtime_execution_id", runtime_execution_id)
        object.__setattr__(
            self,
            "attribution_status",
            AttributionStatus(
                AttributionStatus.ATTRIBUTED
                if business_task_id else self.attribution_status),
        )
        object.__setattr__(
            self, "component", TaskCostComponent(self.component))
        object.__setattr__(
            self, "source_id", str(self.source_id or "").strip())
        object.__setattr__(
            self, "cost_usd", max(0.0, float(self.cost_usd)))
        object.__setattr__(
            self, "usage_known", bool(self.usage_known))
        object.__setattr__(
            self, "execution_completed", bool(self.execution_completed))
        object.__setattr__(
            self, "occurred_at", max(0.0, float(self.occurred_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "business_task_id": self.business_task_id,
            "runtime_execution_id": self.runtime_execution_id,
            "attribution_status": AttributionStatus(
                self.attribution_status).value,
            "component": TaskCostComponent(self.component).value,
            "source_id": self.source_id,
            "cost_usd": self.cost_usd,
            "usage_known": self.usage_known,
            "execution_completed": self.execution_completed,
            "occurred_at": self.occurred_at,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class TaskCostReport:
    task_id: str
    model_cost_usd: float = 0.0
    mcp_cost_usd: float = 0.0
    tool_cost_usd: float = 0.0
    environment_cost_usd: float = 0.0
    total_known_cost_usd: float = 0.0
    complete: bool = False
    covered_components: tuple[TaskCostComponent, ...] = ()
    unknown_components: tuple[TaskCostComponent, ...] = ()
    unknown_sources: tuple[str, ...] = ()
    entries: tuple[TaskCostEntry, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "task_id", str(self.task_id or "").strip())
        if not self.task_id:
            raise ValueError("TaskCostReport.task_id 不能为空")
        for name in (
            "model_cost_usd",
            "mcp_cost_usd",
            "tool_cost_usd",
            "environment_cost_usd",
            "total_known_cost_usd",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(self, "complete", bool(self.complete))
        object.__setattr__(
            self,
            "covered_components",
            tuple(TaskCostComponent(item)
                  for item in self.covered_components),
        )
        object.__setattr__(
            self,
            "unknown_components",
            tuple(TaskCostComponent(item)
                  for item in self.unknown_components),
        )
        object.__setattr__(
            self,
            "unknown_sources",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.unknown_sources
                if str(item).strip()
            )),
        )
        object.__setattr__(self, "entries", tuple(self.entries))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "model_cost_usd": self.model_cost_usd,
            "mcp_cost_usd": self.mcp_cost_usd,
            "tool_cost_usd": self.tool_cost_usd,
            "environment_cost_usd": self.environment_cost_usd,
            "total_known_cost_usd": self.total_known_cost_usd,
            "complete": self.complete,
            "covered_components": [
                TaskCostComponent(item).value
                for item in self.covered_components
            ],
            "unknown_components": [
                TaskCostComponent(item).value
                for item in self.unknown_components
            ],
            "unknown_sources": list(self.unknown_sources),
            "entries": [item.to_dict() for item in self.entries],
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class TaskCostSummaryEntry:
    business_task_id: str
    component: TaskCostSummaryComponent | str
    source_id: str
    cost_usd: float = 0.0
    usage_known: bool = True
    runtime_execution_id: str = ""
    attempt_id: str = ""
    source_ledger: str = ""
    occurred_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "business_task_id", "source_id", "runtime_execution_id",
            "attempt_id", "source_ledger",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.business_task_id or not self.source_id:
            raise ValueError(
                "TaskCostSummaryEntry 需要 business_task_id/source_id")
        object.__setattr__(
            self,
            "component",
            TaskCostSummaryComponent(self.component),
        )
        object.__setattr__(
            self, "cost_usd", max(0.0, float(self.cost_usd)))
        object.__setattr__(self, "usage_known", bool(self.usage_known))
        object.__setattr__(
            self, "occurred_at", max(0.0, float(self.occurred_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "business_task_id": self.business_task_id,
            "runtime_execution_id": self.runtime_execution_id,
            "component": TaskCostSummaryComponent(self.component).value,
            "source_id": self.source_id,
            "source_ledger": self.source_ledger,
            "attempt_id": self.attempt_id,
            "cost_usd": self.cost_usd,
            "usage_known": self.usage_known,
            "occurred_at": self.occurred_at,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class TaskCostSummary:
    business_task_id: str
    runtime_execution_ids: tuple[str, ...] = ()
    model_cost_usd: float = 0.0
    mcp_cost_usd: float = 0.0
    tool_cost_usd: float = 0.0
    environment_cost_usd: float = 0.0
    storage_cost_usd: float = 0.0
    index_cost_usd: float = 0.0
    network_cost_usd: float = 0.0
    human_review_cost_usd: float = 0.0
    compensation_cost_usd: float = 0.0
    retry_cost_usd: float = 0.0
    approval_wait_seconds: float = 0.0
    total_known_cost_usd: float = 0.0
    complete: bool = False
    covered_components: tuple[TaskCostSummaryComponent, ...] = ()
    unknown_components: tuple[TaskCostSummaryComponent, ...] = ()
    unknown_sources: tuple[str, ...] = ()
    entries: tuple[TaskCostSummaryEntry, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "business_task_id",
            str(self.business_task_id or "").strip(),
        )
        if not self.business_task_id:
            raise ValueError("TaskCostSummary.business_task_id 不能为空")
        object.__setattr__(
            self,
            "runtime_execution_ids",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.runtime_execution_ids
                if str(item).strip()
            )),
        )
        for name in (
            "model_cost_usd",
            "mcp_cost_usd",
            "tool_cost_usd",
            "environment_cost_usd",
            "storage_cost_usd",
            "index_cost_usd",
            "network_cost_usd",
            "human_review_cost_usd",
            "compensation_cost_usd",
            "retry_cost_usd",
            "approval_wait_seconds",
            "total_known_cost_usd",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self,
            "covered_components",
            tuple(
                TaskCostSummaryComponent(item)
                for item in self.covered_components
            ),
        )
        object.__setattr__(
            self,
            "unknown_components",
            tuple(
                TaskCostSummaryComponent(item)
                for item in self.unknown_components
            ),
        )
        object.__setattr__(
            self,
            "unknown_sources",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.unknown_sources
                if str(item).strip()
            )),
        )
        object.__setattr__(self, "entries", tuple(self.entries))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "business_task_id": self.business_task_id,
            "runtime_execution_ids": list(self.runtime_execution_ids),
            "model_cost_usd": self.model_cost_usd,
            "mcp_cost_usd": self.mcp_cost_usd,
            "tool_cost_usd": self.tool_cost_usd,
            "environment_cost_usd": self.environment_cost_usd,
            "storage_cost_usd": self.storage_cost_usd,
            "index_cost_usd": self.index_cost_usd,
            "network_cost_usd": self.network_cost_usd,
            "human_review_cost_usd": self.human_review_cost_usd,
            "compensation_cost_usd": self.compensation_cost_usd,
            "retry_cost_usd": self.retry_cost_usd,
            "approval_wait_seconds": self.approval_wait_seconds,
            "total_known_cost_usd": self.total_known_cost_usd,
            "complete": self.complete,
            "covered_components": [
                TaskCostSummaryComponent(item).value
                for item in self.covered_components
            ],
            "unknown_components": [
                TaskCostSummaryComponent(item).value
                for item in self.unknown_components
            ],
            "unknown_sources": list(self.unknown_sources),
            "entries": [item.to_dict() for item in self.entries],
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ErrorRateCategory:
    code: str
    label: str
    count: int = 0
    denominator: int = 0
    rate: float = 0.0
    denominator_label: str = ""
    sources: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", str(self.code or "").strip())
        object.__setattr__(
            self, "label", str(self.label or self.code or "").strip())
        object.__setattr__(self, "count", max(0, int(self.count or 0)))
        object.__setattr__(
            self, "denominator", max(0, int(self.denominator or 0)))
        rate = float(self.rate or 0.0)
        if not rate and self.denominator > 0:
            rate = self.count / self.denominator
        object.__setattr__(self, "rate", max(0.0, min(1.0, rate)))
        object.__setattr__(
            self,
            "denominator_label",
            str(self.denominator_label or "").strip(),
        )
        object.__setattr__(
            self,
            "sources",
            MappingProxyType({
                str(key): max(0, int(value or 0))
                for key, value in self.sources.items()
            }),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "label": self.label,
            "count": self.count,
            "denominator": self.denominator,
            "rate": self.rate,
            "denominator_label": self.denominator_label,
            "sources": dict(self.sources),
        }


@dataclass(frozen=True)
class ErrorRateReport:
    llm_attempts: int = 0
    llm_failures: int = 0
    tool_calls: int = 0
    tool_failures: int = 0
    acceptance_checks: int = 0
    acceptance_failures: int = 0
    categories: tuple[ErrorRateCategory, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "llm_attempts", "llm_failures", "tool_calls", "tool_failures",
            "acceptance_checks", "acceptance_failures",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name) or 0)))
        object.__setattr__(self, "categories", tuple(self.categories))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def category(self, code: str) -> ErrorRateCategory | None:
        for item in self.categories:
            if item.code == code:
                return item
        return None

    def to_dict(self) -> dict[str, object]:
        return {
            "llm_attempts": self.llm_attempts,
            "llm_failures": self.llm_failures,
            "tool_calls": self.tool_calls,
            "tool_failures": self.tool_failures,
            "acceptance_checks": self.acceptance_checks,
            "acceptance_failures": self.acceptance_failures,
            "categories": [item.to_dict() for item in self.categories],
            "by_code": {
                item.code: item.to_dict() for item in self.categories
            },
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class RetryRateReport:
    llm_calls: int = 0
    llm_attempts: int = 0
    llm_retried_calls: int = 0
    llm_retry_attempts: int = 0
    llm_retry_successes: int = 0
    tool_calls: int = 0
    tool_retried_calls: int = 0
    tool_retry_attempts: int = 0
    tool_retry_successes: int = 0
    recovery_decisions: int = 0
    retry_decisions: int = 0
    retry_rate: float = 0.0
    retry_success_rate: float = 0.0
    llm_retry_rate: float = 0.0
    llm_retry_success_rate: float = 0.0
    llm_retry_attempt_rate: float = 0.0
    tool_retry_rate: float = 0.0
    tool_retry_success_rate: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "llm_calls", "llm_attempts", "llm_retried_calls",
            "llm_retry_attempts", "llm_retry_successes", "tool_calls",
            "tool_retried_calls", "tool_retry_attempts",
            "tool_retry_successes", "recovery_decisions",
            "retry_decisions",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name) or 0)))
        for name in (
            "retry_rate", "retry_success_rate", "llm_retry_rate",
            "llm_retry_success_rate", "llm_retry_attempt_rate",
            "tool_retry_rate", "tool_retry_success_rate",
        ):
            value = max(0.0, min(1.0, float(getattr(self, name) or 0.0)))
            object.__setattr__(self, name, value)
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "llm_calls": self.llm_calls,
            "llm_attempts": self.llm_attempts,
            "llm_retried_calls": self.llm_retried_calls,
            "llm_retry_attempts": self.llm_retry_attempts,
            "llm_retry_successes": self.llm_retry_successes,
            "tool_calls": self.tool_calls,
            "tool_retried_calls": self.tool_retried_calls,
            "tool_retry_attempts": self.tool_retry_attempts,
            "tool_retry_successes": self.tool_retry_successes,
            "recovery_decisions": self.recovery_decisions,
            "retry_decisions": self.retry_decisions,
            "retry_rate": self.retry_rate,
            "retry_success_rate": self.retry_success_rate,
            "llm_retry_rate": self.llm_retry_rate,
            "llm_retry_success_rate": self.llm_retry_success_rate,
            "llm_retry_attempt_rate": self.llm_retry_attempt_rate,
            "tool_retry_rate": self.tool_retry_rate,
            "tool_retry_success_rate": self.tool_retry_success_rate,
            "llm": {
                "calls": self.llm_calls,
                "attempts": self.llm_attempts,
                "retried_calls": self.llm_retried_calls,
                "retry_attempts": self.llm_retry_attempts,
                "retry_successes": self.llm_retry_successes,
                "retry_rate": self.llm_retry_rate,
                "retry_success_rate": self.llm_retry_success_rate,
                "retry_attempt_rate": self.llm_retry_attempt_rate,
            },
            "tool": {
                "calls": self.tool_calls,
                "retried_calls": self.tool_retried_calls,
                "retry_attempts": self.tool_retry_attempts,
                "retry_successes": self.tool_retry_successes,
                "retry_rate": self.tool_retry_rate,
                "retry_success_rate": self.tool_retry_success_rate,
            },
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class LoopDepthReport:
    runs: int = 0
    total_steps: int = 0
    average_depth: float = 0.0
    max_depth: int = 0
    p50_depth: float = 0.0
    p95_depth: float = 0.0
    p99_depth: float = 0.0
    phase_transitions: int = 0
    max_steps_hits: int = 0
    phase_counts: Mapping[str, int] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "runs", "total_steps", "max_depth", "phase_transitions",
            "max_steps_hits",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name) or 0)))
        for name in (
            "average_depth", "p50_depth", "p95_depth", "p99_depth",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name) or 0.0)))
        object.__setattr__(
            self,
            "phase_counts",
            MappingProxyType({
                str(key): max(0, int(value or 0))
                for key, value in self.phase_counts.items()
            }),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "runs": self.runs,
            "total_steps": self.total_steps,
            "average_depth": self.average_depth,
            "max_depth": self.max_depth,
            "p50_depth": self.p50_depth,
            "p95_depth": self.p95_depth,
            "p99_depth": self.p99_depth,
            "phase_transitions": self.phase_transitions,
            "max_steps_hits": self.max_steps_hits,
            "phase_counts": dict(self.phase_counts),
            "metadata": dict(self.metadata),
        }


class TaskCostSummaryPort(Protocol):
    def summarize(self, business_task_id: str) -> TaskCostSummary: ...


__all__ = [
    "ErrorRateCategory",
    "ErrorRateReport",
    "LoopDepthReport",
    "RetryRateReport",
    "TaskCostComponent",
    "TaskCostEntry",
    "TaskCostReport",
    "TaskRuntimeMetrics",
    "TaskRuntimeObservation",
    "TaskCostSummary",
    "TaskCostSummaryComponent",
    "TaskCostSummaryEntry",
    "TaskCostSummaryPort",
]
