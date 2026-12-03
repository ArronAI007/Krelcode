"""Runtime task state: status machine, lease, checkpoint and recovery bundle.

Split out of ``contracts.runtime`` so the task definition and the state machine can
be read (and changed) separately."""

from __future__ import annotations

import hashlib, json
from .architecture import ExecutionTopology, RuntimeResponsibilityManifest
from .attribution import AttributionStatus, UsageAttribution
from .gateway_routing_policy import RoutingTaskState
from .isolation import TaskCapabilityGrant
from .recovery_actions import TaskRecoveryProjection, project_task_recovery
from .task_lifecycle import (
    TaskCancelMode,
    TaskContinuation,
    TaskEventCursor,
    TaskRecoveryDecision,
    TaskResultLocation,
)
from .task_phase import TaskPhaseDescriptor
from dataclasses import dataclass, field as dataclass_field
from enum import Enum
from krelcode.contracts.side_effects import TaskSideEffectRecord
from krelcode.contracts.task_lifecycle import TaskErrorInfo
from types import MappingProxyType
from typing import FrozenSet, Mapping, Optional

__all__ = [
    "RuntimeCheckpointRef",
    "RuntimeLease",
    "RuntimeStateRef",
    "RuntimeTaskState",
    "RuntimeTaskStatus",
    "RuntimeTaskTransitionError",
    "TaskRecoveryBundle",
    "validate_task_status_transition",
]


class RuntimeTaskStatus(str, Enum):
    """Lifecycle state owned by a production task runtime."""

    QUEUED = "queued"
    RUNNING = "running"
    WAITING = "waiting"
    WAITING_STORAGE = "waiting_storage"
    PAUSED = "paused"
    RETRYING = "retrying"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    INTERRUPTED = "interrupted"

    @property
    def terminal(self) -> bool:
        return self in {
            RuntimeTaskStatus.COMPLETED,
            RuntimeTaskStatus.FAILED,
            RuntimeTaskStatus.CANCELLED,
            RuntimeTaskStatus.TIMED_OUT,
            RuntimeTaskStatus.INTERRUPTED,
        }

TASK_STATUS_TRANSITIONS: Mapping[
    RuntimeTaskStatus,
    FrozenSet[RuntimeTaskStatus],
] = MappingProxyType({
    RuntimeTaskStatus.QUEUED: frozenset({
        RuntimeTaskStatus.RUNNING,
        RuntimeTaskStatus.WAITING,
        RuntimeTaskStatus.WAITING_STORAGE,
        RuntimeTaskStatus.PAUSED,
        RuntimeTaskStatus.CANCELLING,
        RuntimeTaskStatus.INTERRUPTED,
        RuntimeTaskStatus.FAILED,
    }),
    RuntimeTaskStatus.RUNNING: frozenset({
        RuntimeTaskStatus.WAITING,
        RuntimeTaskStatus.WAITING_STORAGE,
        RuntimeTaskStatus.PAUSED,
        RuntimeTaskStatus.RETRYING,
        RuntimeTaskStatus.CANCELLING,
        RuntimeTaskStatus.CANCELLED,
        RuntimeTaskStatus.INTERRUPTED,
        RuntimeTaskStatus.COMPLETED,
        RuntimeTaskStatus.FAILED,
        RuntimeTaskStatus.TIMED_OUT,
    }),
    RuntimeTaskStatus.WAITING: frozenset({
        RuntimeTaskStatus.QUEUED,
        RuntimeTaskStatus.RUNNING,
        RuntimeTaskStatus.WAITING_STORAGE,
        RuntimeTaskStatus.PAUSED,
        RuntimeTaskStatus.CANCELLING,
        RuntimeTaskStatus.INTERRUPTED,
        RuntimeTaskStatus.FAILED,
    }),
    RuntimeTaskStatus.WAITING_STORAGE: frozenset({
        RuntimeTaskStatus.QUEUED,
        RuntimeTaskStatus.RUNNING,
        RuntimeTaskStatus.PAUSED,
        RuntimeTaskStatus.CANCELLING,
        RuntimeTaskStatus.INTERRUPTED,
        RuntimeTaskStatus.FAILED,
    }),
    RuntimeTaskStatus.PAUSED: frozenset({
        RuntimeTaskStatus.QUEUED,
        RuntimeTaskStatus.RUNNING,
        RuntimeTaskStatus.WAITING,
        RuntimeTaskStatus.WAITING_STORAGE,
        RuntimeTaskStatus.CANCELLING,
        RuntimeTaskStatus.INTERRUPTED,
        RuntimeTaskStatus.FAILED,
    }),
    RuntimeTaskStatus.RETRYING: frozenset({
        RuntimeTaskStatus.RUNNING,
        RuntimeTaskStatus.WAITING_STORAGE,
        RuntimeTaskStatus.PAUSED,
        RuntimeTaskStatus.CANCELLING,
        RuntimeTaskStatus.INTERRUPTED,
        RuntimeTaskStatus.FAILED,
        RuntimeTaskStatus.TIMED_OUT,
    }),
    RuntimeTaskStatus.CANCELLING: frozenset({
        RuntimeTaskStatus.CANCELLED,
        RuntimeTaskStatus.INTERRUPTED,
        RuntimeTaskStatus.FAILED,
    }),
    RuntimeTaskStatus.INTERRUPTED: frozenset({
        RuntimeTaskStatus.QUEUED,
        RuntimeTaskStatus.RUNNING,
        RuntimeTaskStatus.WAITING,
        RuntimeTaskStatus.WAITING_STORAGE,
        RuntimeTaskStatus.CANCELLING,
        RuntimeTaskStatus.FAILED,
    }),
    RuntimeTaskStatus.COMPLETED: frozenset(),
    RuntimeTaskStatus.FAILED: frozenset(),
    RuntimeTaskStatus.CANCELLED: frozenset(),
    RuntimeTaskStatus.TIMED_OUT: frozenset(),
})

class RuntimeTaskTransitionError(RuntimeError):
    """Raised when a runtime task attempts an invalid status transition."""

def validate_task_status_transition(
    current: RuntimeTaskStatus | str,
    target: RuntimeTaskStatus | str,
) -> RuntimeTaskStatus:
    source_status = RuntimeTaskStatus(current)
    target_status = RuntimeTaskStatus(target)
    if source_status is target_status:
        return target_status
    if target_status not in TASK_STATUS_TRANSITIONS[source_status]:
        raise RuntimeTaskTransitionError(
            f"非法 Task 状态转换: "
            f"{source_status.value} -> {target_status.value}")
    return target_status

@dataclass(frozen=True)
class RuntimeLease:
    """Ownership proof for one physically running task."""

    lease_id: str
    task_id: str
    owner: str
    acquired_at: float
    expires_at: float
    workspace_id: str = ""
    execution_epoch: int = 0
    fence_token: str = ""
    heartbeat_at: float = 0.0

    def __post_init__(self) -> None:
        for name in (
            "lease_id", "task_id", "owner", "workspace_id", "fence_token",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "acquired_at", max(0.0, float(self.acquired_at)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        object.__setattr__(
            self, "execution_epoch", max(0, int(self.execution_epoch)))
        object.__setattr__(
            self, "heartbeat_at", max(0.0, float(self.heartbeat_at)))

@dataclass(frozen=True)
class RuntimeCheckpointRef:
    """Content-light reference to durable task or context state."""

    checkpoint_id: str
    kind: str
    session_id: str = ""
    turn_id: str = ""
    task_id: str = ""
    digest: str = ""
    path: str = ""
    safe_to_resume: bool = True
    state_snapshot_id: str = ""
    idempotency_key: str = ""
    environment_digest: str = ""
    pending_side_effects: tuple[str, ...] = ()
    created_at: float = 0.0
    metadata: Mapping[str, object] = dataclass_field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "checkpoint_id", str(self.checkpoint_id or ""))
        object.__setattr__(self, "kind", str(self.kind or "context"))
        for name in (
            "session_id", "turn_id", "task_id", "digest", "path",
            "state_snapshot_id", "idempotency_key", "environment_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "safe_to_resume", bool(self.safe_to_resume))
        object.__setattr__(
            self,
            "pending_side_effects",
            tuple(dict.fromkeys(
                text for item in self.pending_side_effects
                if (text := str(item).strip())
            )),
        )
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at or 0.0)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

@dataclass(frozen=True)
class RuntimeTaskState:
    """Physical task state exchanged across the runtime boundary."""

    task_id: str
    turn_id: str
    status: RuntimeTaskStatus
    business_task_id: str = ""
    runtime_execution_id: str = ""
    attribution_status: AttributionStatus | str = (
        AttributionStatus.UNATTRIBUTED)
    lease: Optional[RuntimeLease] = None
    checkpoint: Optional[RuntimeCheckpointRef] = None
    sequence: int = 0
    error: str = ""
    attempts: int = 0
    deadline_at: Optional[float] = None
    started_at: Optional[float] = None
    paused_at: Optional[float] = None
    resume_from_checkpoint_id: str = ""
    updated_at: float = 0.0
    wait_reason: str = ""
    wait_kind: str = ""
    resume_token: str = ""
    waiting_since: Optional[float] = None
    resumed_at: Optional[float] = None
    parent_task_id: str = ""
    root_task_id: str = ""
    creator: str = ""
    executor: str = ""
    event_cursor: TaskEventCursor = dataclass_field(
        default_factory=TaskEventCursor)
    result: Optional[TaskResultLocation] = None
    error_info: Optional[TaskErrorInfo] = None
    continuation: Optional[TaskContinuation] = None
    phase: Optional[TaskPhaseDescriptor] = None
    side_effects: tuple[TaskSideEffectRecord, ...] = ()
    cancel_mode: TaskCancelMode | str = TaskCancelMode.COOPERATIVE
    cancel_requested: bool = False
    recovery_decision: Optional[TaskRecoveryDecision] = None
    environment_digest: str = ""
    workspace_id: str = ""
    workspace_generation: int = 0
    workspace_snapshot_id: str = ""
    artifact_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    execution_epoch: int = 0
    fence_token: str = ""
    worker_id: str = ""
    heartbeat_at: float = 0.0
    environment_template_id: str = ""
    environment_template_version: str = ""
    environment_template_digest: str = ""
    dependency_lock_digest: str = ""
    base_snapshot_id: str = ""
    reset_generation: int = 0
    responsibility_manifest: Optional[RuntimeResponsibilityManifest] = None
    execution_topology: Optional[ExecutionTopology] = None
    capability_grant: Optional[TaskCapabilityGrant] = None
    attribution: UsageAttribution = dataclass_field(
        default_factory=UsageAttribution)
    routing_state: RoutingTaskState = dataclass_field(
        default_factory=RoutingTaskState)

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", RuntimeTaskStatus(self.status))
        object.__setattr__(self, "cancel_mode", TaskCancelMode(self.cancel_mode))
        for name in (
            "task_id", "turn_id", "business_task_id", "runtime_execution_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        business_task_id = (
            self.business_task_id or self.attribution.business_task_id)
        runtime_execution_id = self.runtime_execution_id or self.task_id
        object.__setattr__(self, "business_task_id", business_task_id)
        object.__setattr__(
            self, "runtime_execution_id", runtime_execution_id)
        object.__setattr__(
            self,
            "attribution_status",
            AttributionStatus(
                AttributionStatus.ATTRIBUTED
                if business_task_id else (
                    self.attribution_status
                    if not self.attribution.business_task_id
                    else self.attribution.attribution_status
                )
            ),
        )
        if business_task_id:
            object.__setattr__(
                self,
                "attribution",
                self.attribution.merged(
                    business_task_id=business_task_id,
                    runtime_execution_id=runtime_execution_id,
                    attribution_status=AttributionStatus.ATTRIBUTED,
                ),
            )
        else:
            object.__setattr__(
                self,
                "attribution",
                UsageAttribution(
                    principal_id=self.attribution.principal_id,
                    tenant_id=self.attribution.tenant_id,
                    organization_id=self.attribution.organization_id,
                    project_id=self.attribution.project_id,
                    workspace_id=self.attribution.workspace_id,
                    agent_id=self.attribution.agent_id,
                    workload_id=self.attribution.workload_id,
                    task_type=self.attribution.task_type,
                    runtime_execution_id=runtime_execution_id,
                    attribution_status=AttributionStatus.UNATTRIBUTED,
                ),
            )
        object.__setattr__(
            self,
            "side_effects",
            tuple(self.side_effects or ()),
        )
        phase = self.phase
        if isinstance(phase, Mapping):
            phase = TaskPhaseDescriptor.from_dict(phase)
        if phase is not None and not isinstance(
            phase, TaskPhaseDescriptor):
            raise TypeError("RuntimeTaskState.phase 类型无效")
        object.__setattr__(self, "phase", phase)
        for name in (
            "parent_task_id", "root_task_id", "creator", "executor",
            "environment_digest", "workspace_id", "fence_token", "worker_id",
            "environment_template_id", "environment_template_version",
            "environment_template_digest", "dependency_lock_digest",
            "base_snapshot_id", "workspace_snapshot_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "execution_epoch", max(0, int(self.execution_epoch)))
        object.__setattr__(
            self, "workspace_generation",
            max(0, int(self.workspace_generation)))
        object.__setattr__(
            self,
            "artifact_refs",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.artifact_refs
                if str(item).strip())),
        )
        object.__setattr__(
            self,
            "evidence_refs",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.evidence_refs
                if str(item).strip())),
        )
        object.__setattr__(
            self, "heartbeat_at", max(0.0, float(self.heartbeat_at)))
        object.__setattr__(
            self, "reset_generation", max(0, int(self.reset_generation)))

    @property
    def recovery_action(self) -> TaskRecoveryProjection:
        return project_task_recovery(
            task_id=self.task_id,
            status=self.status.value,
            side_effects=self.side_effects,
            recovery_decision=self.recovery_decision,
            wait_kind=self.wait_kind,
        )

@dataclass(frozen=True)
class RuntimeStateRef:
    """Opaque reference to one immutable task-state revision."""

    state_id: str
    task_id: str
    turn_id: str
    sequence: int
    updated_at: float
    checkpoint: Optional[RuntimeCheckpointRef] = None
    workspace_id: str = ""
    workspace_generation: int = 0
    workspace_snapshot_id: str = ""
    artifact_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    execution_epoch: int = 0
    fence_token: str = ""
    environment_template_id: str = ""
    environment_template_version: str = ""
    environment_template_digest: str = ""
    dependency_lock_digest: str = ""
    base_snapshot_id: str = ""
    reset_generation: int = 0

@dataclass(frozen=True)
class TaskRecoveryBundle:
    """Immutable state revision attached to a durable checkpoint."""

    bundle_id: str
    task_id: str
    checkpoint_id: str
    state_sequence: int
    event_cursor: TaskEventCursor
    task_status: RuntimeTaskStatus | str
    continuation: Optional[TaskContinuation] = None
    side_effect_statuses: tuple[Mapping[str, object], ...] = ()
    workspace_generation: int = 0
    workspace_snapshot_id: str = ""
    environment_digest: str = ""
    recovery_policy_version: str = "1"
    state_payload: Mapping[str, object] = dataclass_field(
        default_factory=dict)
    task_spec_payload: Mapping[str, object] = dataclass_field(
        default_factory=dict)
    child_tasks: tuple[Mapping[str, object], ...] = ()
    wait_records: tuple[Mapping[str, object], ...] = ()
    event_snapshot_id: str = ""
    created_at: float = 0.0

    def __post_init__(self) -> None:
        for name in (
            "bundle_id", "task_id", "checkpoint_id",
            "workspace_snapshot_id", "environment_digest",
            "recovery_policy_version", "event_snapshot_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.bundle_id or not self.task_id:
            raise ValueError("TaskRecoveryBundle 缺少 bundle_id/task_id")
        object.__setattr__(
            self, "state_sequence",
            max(0, int(self.state_sequence)),
        )
        object.__setattr__(
            self, "task_status", RuntimeTaskStatus(self.task_status))
        object.__setattr__(
            self, "workspace_generation",
            max(0, int(self.workspace_generation)),
        )
        object.__setattr__(
            self,
            "side_effect_statuses",
            tuple(
                MappingProxyType(dict(item))
                for item in self.side_effect_statuses
                if isinstance(item, Mapping)
            ),
        )
        object.__setattr__(
            self,
            "state_payload",
            MappingProxyType(dict(self.state_payload)),
        )
        object.__setattr__(
            self,
            "task_spec_payload",
            MappingProxyType(dict(self.task_spec_payload)),
        )
        object.__setattr__(
            self,
            "child_tasks",
            tuple(
                MappingProxyType(dict(item))
                for item in self.child_tasks
                if isinstance(item, Mapping)
            ),
        )
        object.__setattr__(
            self,
            "wait_records",
            tuple(
                MappingProxyType(dict(item))
                for item in self.wait_records
                if isinstance(item, Mapping)
            ),
        )
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(
            self.to_dict(include_digest=False),
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")).hexdigest()

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        payload: dict[str, object] = {
            "bundle_id": self.bundle_id,
            "task_id": self.task_id,
            "checkpoint_id": self.checkpoint_id,
            "state_sequence": self.state_sequence,
            "event_cursor": self.event_cursor.to_dict(),
            "task_status": RuntimeTaskStatus(self.task_status).value,
            "continuation": (
                self.continuation.to_dict()
                if self.continuation is not None else None),
            "side_effect_statuses": [
                dict(item) for item in self.side_effect_statuses
            ],
            "workspace_generation": self.workspace_generation,
            "workspace_snapshot_id": self.workspace_snapshot_id,
            "environment_digest": self.environment_digest,
            "recovery_policy_version": self.recovery_policy_version,
            "state_payload": dict(self.state_payload),
            "task_spec_payload": dict(self.task_spec_payload),
            "child_tasks": [dict(item) for item in self.child_tasks],
            "wait_records": [dict(item) for item in self.wait_records],
            "event_snapshot_id": self.event_snapshot_id,
            "created_at": self.created_at,
        }
        if include_digest:
            payload["digest"] = self.digest
        return payload
