"""Task, session, turn and cost ledger contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping

from .attribution import AttributionStatus
from .task_observability import TaskCostComponent


class TaskUsageAllocationMode(str, Enum):
    EXCLUSIVE = "exclusive"
    BY_TURN = "by_turn"
    EXPLICIT_SHARE = "explicit_share"


class TaskAggregationMode(str, Enum):
    INCLUSIVE = "inclusive"
    ADDITIVE = "additive"


@dataclass(frozen=True)
class TaskTurnLink:
    business_task_id: str = ""
    runtime_execution_id: str = ""
    session_id: str = ""
    turn_id: str = ""
    call_ids: tuple[str, ...] = ()
    allocation_mode: TaskUsageAllocationMode | str = (
        TaskUsageAllocationMode.EXCLUSIVE)
    explicit_share: float = 1.0

    def __post_init__(self) -> None:
        for name in (
            "business_task_id",
            "runtime_execution_id",
            "session_id",
            "turn_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.business_task_id and not self.runtime_execution_id:
            raise ValueError(
                "TaskTurnLink 需要 business_task_id 或 runtime_execution_id")
        object.__setattr__(
            self,
            "call_ids",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.call_ids
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self,
            "allocation_mode",
            TaskUsageAllocationMode(self.allocation_mode),
        )
        object.__setattr__(
            self,
            "explicit_share",
            min(1.0, max(0.0, float(self.explicit_share))),
        )

    @property
    def task_key(self) -> str:
        return self.business_task_id or self.runtime_execution_id

    @property
    def attribution_status(self) -> AttributionStatus:
        return (
            AttributionStatus.ATTRIBUTED
            if self.business_task_id
            else AttributionStatus.UNATTRIBUTED
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "business_task_id": self.business_task_id,
            "runtime_execution_id": self.runtime_execution_id,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "call_ids": list(self.call_ids),
            "allocation_mode": TaskUsageAllocationMode(
                self.allocation_mode).value,
            "explicit_share": self.explicit_share,
            "attribution_status": self.attribution_status.value,
        }


@dataclass(frozen=True)
class TaskSessionTurnIndex:
    links: tuple[TaskTurnLink, ...] = ()
    approval_wait_by_task: Mapping[str, float] = field(
        default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "links", tuple(self.links))
        object.__setattr__(
            self,
            "approval_wait_by_task",
            MappingProxyType({
                str(key): max(0.0, float(value))
                for key, value in self.approval_wait_by_task.items()
            }),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def session_ids(self, task_key: str) -> tuple[str, ...]:
        return tuple(dict.fromkeys(
            item.session_id
            for item in self.links
            if item.task_key == task_key and item.session_id
        ))

    def turn_ids(self, task_key: str) -> tuple[str, ...]:
        return tuple(dict.fromkeys(
            item.turn_id
            for item in self.links
            if item.task_key == task_key and item.turn_id
        ))

    def allocate_call(
        self,
        call_id: str,
    ) -> tuple[tuple[TaskTurnLink, float], ...]:
        """Return non-overlapping shares for a possibly shared call."""

        matching = [
            item for item in self.links if call_id in item.call_ids
        ]
        if not matching:
            return ()
        if len(matching) == 1:
            return ((matching[0], 1.0),)
        if any(
            TaskUsageAllocationMode(item.allocation_mode)
            is TaskUsageAllocationMode.EXCLUSIVE
            for item in matching
        ):
            raise ValueError(
                f"共享 call {call_id} 不能使用 exclusive 分摊")
        explicit_total = sum(
            item.explicit_share
            for item in matching
            if TaskUsageAllocationMode(item.allocation_mode)
            is TaskUsageAllocationMode.EXPLICIT_SHARE
        )
        if explicit_total > 1.0 + 1e-9:
            raise ValueError(
                f"共享 call {call_id} 的显式分摊超过 1")
        by_turn_count = sum(
            1 for item in matching
            if TaskUsageAllocationMode(item.allocation_mode)
            is TaskUsageAllocationMode.BY_TURN
        )
        by_turn_share = (
            max(0.0, 1.0 - explicit_total) / by_turn_count
            if by_turn_count else 0.0
        )
        result: list[tuple[TaskTurnLink, float]] = []
        for item in matching:
            mode = TaskUsageAllocationMode(item.allocation_mode)
            share = (
                item.explicit_share
                if mode is TaskUsageAllocationMode.EXPLICIT_SHARE
                else by_turn_share
            )
            result.append((item, share))
        return tuple(result)

    def to_dict(self) -> dict[str, object]:
        return {
            "links": [item.to_dict() for item in self.links],
            "approval_wait_by_task": dict(self.approval_wait_by_task),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class TaskLedgerReport:
    task_id: str
    parent_task_id: str = ""
    root_task_id: str = ""
    business_task_id: str = ""
    runtime_execution_ids: tuple[str, ...] = ()
    attribution_status: AttributionStatus | str = (
        AttributionStatus.UNATTRIBUTED)
    session_ids: tuple[str, ...] = ()
    turn_count: int = 0
    attempt_count: int = 0
    recovery_count: int = 0
    approval_wait_seconds: float = 0.0
    outcome_id: str = ""
    model_cost_usd: float = 0.0
    mcp_cost_usd: float = 0.0
    tool_cost_usd: float = 0.0
    environment_cost_usd: float = 0.0
    recovery_cost_usd: float = 0.0
    direct_known_cost_usd: float = 0.0
    total_known_cost_usd: float = 0.0
    complete: bool = False
    aggregation_mode: TaskAggregationMode | str = (
        TaskAggregationMode.INCLUSIVE)
    covered_components: tuple[TaskCostComponent, ...] = ()
    unknown_components: tuple[TaskCostComponent, ...] = ()
    unknown_sources: tuple[str, ...] = ()
    child_reports: tuple["TaskLedgerReport", ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "task_id", str(self.task_id or "").strip())
        if not self.task_id:
            raise ValueError("TaskLedgerReport.task_id 不能为空")
        object.__setattr__(
            self,
            "business_task_id",
            str(self.business_task_id or "").strip(),
        )
        object.__setattr__(
            self,
            "parent_task_id",
            str(self.parent_task_id or "").strip(),
        )
        object.__setattr__(
            self,
            "root_task_id",
            str(self.root_task_id or "").strip(),
        )
        for name in (
            "runtime_execution_ids",
            "session_ids",
            "unknown_sources",
        ):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip() for item in getattr(self, name)
                    if str(item).strip()
                )),
            )
        for name in (
            "turn_count",
            "attempt_count",
            "recovery_count",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        for name in (
            "approval_wait_seconds",
            "model_cost_usd",
            "mcp_cost_usd",
            "tool_cost_usd",
            "environment_cost_usd",
            "recovery_cost_usd",
            "direct_known_cost_usd",
            "total_known_cost_usd",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self,
            "attribution_status",
            AttributionStatus(self.attribution_status),
        )
        object.__setattr__(
            self,
            "aggregation_mode",
            TaskAggregationMode(self.aggregation_mode),
        )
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
            self, "child_reports", tuple(self.child_reports))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "parent_task_id": self.parent_task_id,
            "root_task_id": self.root_task_id,
            "business_task_id": self.business_task_id,
            "runtime_execution_ids": list(self.runtime_execution_ids),
            "attribution_status": AttributionStatus(
                self.attribution_status).value,
            "session_ids": list(self.session_ids),
            "turn_count": self.turn_count,
            "attempt_count": self.attempt_count,
            "recovery_count": self.recovery_count,
            "approval_wait_seconds": self.approval_wait_seconds,
            "outcome_id": self.outcome_id,
            "model_cost_usd": self.model_cost_usd,
            "mcp_cost_usd": self.mcp_cost_usd,
            "tool_cost_usd": self.tool_cost_usd,
            "environment_cost_usd": self.environment_cost_usd,
            "recovery_cost_usd": self.recovery_cost_usd,
            "direct_known_cost_usd": self.direct_known_cost_usd,
            "total_known_cost_usd": self.total_known_cost_usd,
            "complete": self.complete,
            "aggregation_mode": TaskAggregationMode(
                self.aggregation_mode).value,
            "covered_components": [
                TaskCostComponent(item).value
                for item in self.covered_components
            ],
            "unknown_components": [
                TaskCostComponent(item).value
                for item in self.unknown_components
            ],
            "unknown_sources": list(self.unknown_sources),
            "child_reports": [
                item.to_dict() for item in self.child_reports
            ],
            "metadata": dict(self.metadata),
        }


__all__ = [
    "TaskAggregationMode",
    "TaskLedgerReport",
    "TaskSessionTurnIndex",
    "TaskTurnLink",
    "TaskUsageAllocationMode",
]
