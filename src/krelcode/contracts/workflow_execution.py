"""Contracts for executing Plan DAG nodes as Runtime sub-tasks."""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence

from krelcode.contracts.plan import PlanNode
from krelcode.contracts.plan_control import PlanControl
from krelcode.contracts.runtime_state import RuntimeTaskState
from krelcode.contracts.runtime_task import TaskSubmission


class WorkflowNodeExecutionStatus(str, Enum):
    SUBMITTED = "submitted"
    RUNNING = "running"
    WAITING = "waiting"
    BLOCKED = "blocked"
    REUSED = "reused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    LATE = "late"
    CANCELLATION_FAILED = "cancellation_failed"


class WorkflowBranchCancellationStatus(str, Enum):
    REQUESTED = "requested"
    CANCELLED = "cancelled"
    FAILED = "failed"
    ALREADY_TERMINAL = "already_terminal"
    NOT_STARTED = "not_started"


@dataclass(frozen=True)
class WorkflowNodeExecution:
    run_id: str
    plan_id: str
    plan_revision_id: str
    node_id: str
    status: WorkflowNodeExecutionStatus | str = (
        WorkflowNodeExecutionStatus.SUBMITTED)
    execution_id: str = ""
    runtime_task_id: str = ""
    wait_id: str = ""
    approval_case_id: str = ""
    checkpoint_id: str = ""
    reuse_binding_id: str = ""
    submitted_at: float = 0.0
    updated_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "run_id", "plan_id", "plan_revision_id", "node_id",
            "execution_id", "runtime_task_id", "wait_id",
            "approval_case_id", "checkpoint_id", "reuse_binding_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not all((
            self.run_id, self.plan_id, self.plan_revision_id, self.node_id,
        )):
            raise ValueError(
                "WorkflowNodeExecution 缺少 run/plan/revision/node")
        object.__setattr__(
            self, "status", WorkflowNodeExecutionStatus(self.status))
        if not self.execution_id:
            identity = ":".join((
                self.run_id,
                self.plan_id,
                self.plan_revision_id,
                self.node_id,
            ))
            object.__setattr__(
                self,
                "execution_id",
                "workflow-node-" + hashlib.sha256(
                    identity.encode("utf-8")).hexdigest()[:24],
            )
        object.__setattr__(
            self, "submitted_at", max(0.0, float(self.submitted_at)))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "execution_id": self.execution_id,
            "run_id": self.run_id,
            "plan_id": self.plan_id,
            "plan_revision_id": self.plan_revision_id,
            "node_id": self.node_id,
            "status": WorkflowNodeExecutionStatus(self.status).value,
            "runtime_task_id": self.runtime_task_id,
            "wait_id": self.wait_id,
            "approval_case_id": self.approval_case_id,
            "checkpoint_id": self.checkpoint_id,
            "reuse_binding_id": self.reuse_binding_id,
            "submitted_at": self.submitted_at,
            "updated_at": self.updated_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls, raw: Mapping[str, object],
    ) -> "WorkflowNodeExecution":
        metadata = raw.get("metadata")
        return cls(
            run_id=str(raw.get("run_id") or ""),
            plan_id=str(raw.get("plan_id") or ""),
            plan_revision_id=str(
                raw.get("plan_revision_id") or ""),
            node_id=str(raw.get("node_id") or ""),
            status=str(raw.get("status") or "submitted"),
            execution_id=str(raw.get("execution_id") or ""),
            runtime_task_id=str(raw.get("runtime_task_id") or ""),
            wait_id=str(raw.get("wait_id") or ""),
            approval_case_id=str(raw.get("approval_case_id") or ""),
            checkpoint_id=str(raw.get("checkpoint_id") or ""),
            reuse_binding_id=str(raw.get("reuse_binding_id") or ""),
            submitted_at=float(str(raw.get("submitted_at") or 0.0)),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
            metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
        )


@dataclass(frozen=True)
class WorkflowBranchCancellation:
    run_id: str
    join_node_id: str
    branch_node_id: str
    status: WorkflowBranchCancellationStatus | str
    runtime_task_id: str = ""
    requested_at: float = field(default_factory=time.time)
    resolved_at: float = 0.0
    reason: str = ""
    side_effect_ids: tuple[str, ...] = ()
    compensation_required: bool = False

    def __post_init__(self) -> None:
        for name in (
            "run_id", "join_node_id", "branch_node_id",
            "runtime_task_id", "reason",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not all((
            self.run_id, self.join_node_id, self.branch_node_id,
        )):
            raise ValueError(
                "WorkflowBranchCancellation 缺少 run/join/branch")
        object.__setattr__(
            self,
            "status",
            WorkflowBranchCancellationStatus(self.status),
        )
        object.__setattr__(
            self, "requested_at", max(0.0, float(self.requested_at)))
        object.__setattr__(
            self, "resolved_at", max(0.0, float(self.resolved_at)))
        object.__setattr__(
            self,
            "side_effect_ids",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.side_effect_ids
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self,
            "compensation_required",
            bool(self.compensation_required),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "join_node_id": self.join_node_id,
            "branch_node_id": self.branch_node_id,
            "status": WorkflowBranchCancellationStatus(self.status).value,
            "runtime_task_id": self.runtime_task_id,
            "requested_at": self.requested_at,
            "resolved_at": self.resolved_at,
            "reason": self.reason,
            "side_effect_ids": list(self.side_effect_ids),
            "compensation_required": self.compensation_required,
        }


@dataclass(frozen=True)
class WorkflowLateResult:
    run_id: str
    join_node_id: str
    branch_node_id: str
    runtime_task_id: str
    runtime_status: str
    observed_at: float = field(default_factory=time.time)
    message: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "run_id", "join_node_id", "branch_node_id",
            "runtime_task_id", "runtime_status", "message",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not all((
            self.run_id, self.join_node_id, self.branch_node_id,
        )):
            raise ValueError(
                "WorkflowLateResult 缺少 run/join/branch")
        object.__setattr__(
            self, "observed_at", max(0.0, float(self.observed_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "join_node_id": self.join_node_id,
            "branch_node_id": self.branch_node_id,
            "runtime_task_id": self.runtime_task_id,
            "runtime_status": self.runtime_status,
            "observed_at": self.observed_at,
            "message": self.message,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class WorkflowExecutionCycle:
    plan: PlanControl
    executions: tuple[WorkflowNodeExecution, ...] = ()
    cancellations: tuple[WorkflowBranchCancellation, ...] = ()
    late_results: tuple[WorkflowLateResult, ...] = ()
    reason: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "executions", tuple(self.executions))
        object.__setattr__(self, "cancellations", tuple(self.cancellations))
        object.__setattr__(self, "late_results", tuple(self.late_results))
        object.__setattr__(self, "reason", str(self.reason or ""))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def requires_reconciliation(self) -> bool:
        return any(
            WorkflowBranchCancellationStatus(item.status)
            is WorkflowBranchCancellationStatus.FAILED
            or item.compensation_required
            for item in self.cancellations
        )


class WorkflowNodeExecutionStorePort(Protocol):
    def put(
        self, execution: WorkflowNodeExecution,
    ) -> WorkflowNodeExecution: ...

    def get(
        self, execution_id: str,
    ) -> WorkflowNodeExecution | None: ...

    def for_node(
        self,
        run_id: str,
        plan_revision_id: str,
        node_id: str,
    ) -> WorkflowNodeExecution | None: ...

    def list_for_run(
        self, run_id: str,
    ) -> tuple[WorkflowNodeExecution, ...]: ...


class WorkflowNodeSubmissionFactoryPort(Protocol):
    def build_submission(
        self,
        *,
        run_id: str,
        plan: PlanControl,
        node: PlanNode,
        inputs: Mapping[str, object],
        prior_executions: Sequence[WorkflowNodeExecution],
        existing_task_id: str = "",
    ) -> TaskSubmission | None: ...


class WorkflowNodeOutputProjectorPort(Protocol):
    def project(
        self,
        *,
        node: PlanNode,
        state: RuntimeTaskState,
        result: str,
    ) -> Mapping[str, object]: ...


class WorkflowWaitResolverPort(Protocol):
    def resolve(
        self,
        *,
        task_id: str,
        state: RuntimeTaskState,
    ) -> tuple[str, str]: ...


class PlanWorkflowDispatchPort(Protocol):
    """Explicit plan -> Runtime node dispatch boundary (composed by bootstrap)."""

    async def dispatch(
        self,
        control: PlanControl,
        *,
        template: TaskSubmission | None = None,
    ) -> PlanControl: ...


__all__ = [
    "PlanWorkflowDispatchPort",
    "WorkflowBranchCancellation",
    "WorkflowBranchCancellationStatus",
    "WorkflowExecutionCycle",
    "WorkflowLateResult",
    "WorkflowNodeExecution",
    "WorkflowNodeExecutionStatus",
    "WorkflowNodeExecutionStorePort",
    "WorkflowNodeOutputProjectorPort",
    "WorkflowNodeSubmissionFactoryPort",
    "WorkflowWaitResolverPort",
]
