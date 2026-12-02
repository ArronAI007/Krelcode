"""Provider-neutral runtime and permission values.

These values are shared by the agent loop, tool catalogue, approval policy,
subagents and prompt assembly.  They deliberately depend only on the standard
library so no adapter layer has to import another adapter to describe runtime
state.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field as dataclass_field, replace
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    Callable,
    FrozenSet,
    Mapping,
    Optional,
    Protocol,
    runtime_checkable,
    Sequence,
)

from ..core.events import EventBus
from ..core.messages import ImageRef, SteeringInput
from .application import ApplicationRequest, TaskBudget
from .architecture import ExecutionTopology, RuntimeResponsibilityManifest
from .attribution import AttributionStatus, UsageAttribution, stable_project_id
from .execution_fence import ExecutionFence
from .gateway_routing_policy import RoutingTaskState
from .checkpoint import (
    CheckpointMetricsSummary,
    CheckpointPruneResult,
    CheckpointRetentionPolicy,
    CheckpointTrigger,
    IncrementalCheckpointDecision,
)
from .isolation import TaskCapabilityGrant
from .environment import EnvironmentInstance
from .runtime_release import (
    RUNTIME_RELEASE_SCHEMA_VERSION,
    RuntimeReleaseManifest,
)
from .identity import (
    HarnessReleaseIdentity,
    RuntimeIdentity,
    RuntimeSandboxBinding,
)
from .loop import WaitCondition
from .task_lifecycle import (
    EventLogIntegrityResult,
    SideEffectCommitPhase,
    SideEffectIdempotencyCapability,
    SideEffectStatus,
    SideEffectSubmissionCertainty,
    TaskAttachment,
    TaskCancelMode,
    TaskContinuation,
    TaskErrorClass,
    TaskErrorInfo,
    TaskEventCursor,
    TaskEventCompactionResult,
    TaskEventRetentionPolicy,
    TaskRecoveryDecision,
    TaskRecoveryVerifierPort,
    TaskResultLocation,
    TaskSideEffectRecord,
)
from .task_phase import TaskPhaseDescriptor
from .recovery_actions import TaskRecoveryProjection, project_task_recovery

if TYPE_CHECKING:
    from .agent import AgentContract

class RunMode(str, Enum):
    """当前进程发起查询的运行形态；工具池和权限据此做差异化暴露。"""

    REPL = "repl"
    PRINT = "print"
    JSON = "json"
    SDK = "sdk"
    REVIEW = "review"
    SUBAGENT = "subagent"


class PermissionMode(str, Enum):
    DEFAULT = "default"
    READ_ONLY = "read-only"
    AUTO_APPROVE = "auto-approve"
    PLAN = "plan"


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


class TaskPriority(str, Enum):
    """Business-facing priority tier independent from Runtime status."""

    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"

    @property
    def score(self) -> int:
        return {
            TaskPriority.LOW: 0,
            TaskPriority.NORMAL: 1,
            TaskPriority.HIGH: 2,
            TaskPriority.URGENT: 3,
        }[self]


@dataclass(frozen=True)
class TaskSelectionConstraints:
    """Declarative Agent/Runtime conditions attached to an async submission."""

    route_key: str = ""
    agent_definition: str = ""
    capability_tags: tuple[str, ...] = ()
    version_range: str = ""
    environment_requirements: tuple[str, ...] = ()
    workspace_id: str = ""
    runtime_release_id: str = ""
    runtime_release_hash: str = ""
    metadata: Mapping[str, object] = dataclass_field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "route_key", "agent_definition", "version_range",
            "workspace_id", "runtime_release_id", "runtime_release_hash",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        for name in ("capability_tags", "environment_requirements"):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip().casefold()
                    for item in getattr(self, name)
                    if str(item).strip()
                )),
            )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "route_key": self.route_key,
            "agent_definition": self.agent_definition,
            "capability_tags": list(self.capability_tags),
            "version_range": self.version_range,
            "environment_requirements": list(
                self.environment_requirements),
            "workspace_id": self.workspace_id,
            "runtime_release_id": self.runtime_release_id,
            "runtime_release_hash": self.runtime_release_hash,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls,
        raw: object,
    ) -> "TaskSelectionConstraints":
        value = raw if isinstance(raw, Mapping) else {}
        return cls(
            route_key=str(value.get("route_key") or ""),
            agent_definition=str(value.get("agent_definition") or ""),
            capability_tags=_runtime_string_tuple(
                value.get("capability_tags")),
            version_range=str(value.get("version_range") or ""),
            environment_requirements=_runtime_string_tuple(
                value.get("environment_requirements")),
            workspace_id=str(value.get("workspace_id") or ""),
            runtime_release_id=str(
                value.get("runtime_release_id") or ""),
            runtime_release_hash=str(
                value.get("runtime_release_hash") or ""),
            metadata=_runtime_mapping(value.get("metadata")),
        )


@dataclass(frozen=True)
class AcceptanceContractReference:
    """Reference to the existing ApplicationRequest acceptance contract."""

    contract_id: str
    version: str = ""
    digest: str = ""

    def __post_init__(self) -> None:
        for name in ("contract_id", "version", "digest"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.contract_id:
            raise ValueError(
                "AcceptanceContractReference.contract_id 不能为空")

    def to_dict(self) -> dict[str, object]:
        return {
            "contract_id": self.contract_id,
            "version": self.version,
            "digest": self.digest,
        }

    @classmethod
    def from_mapping(
        cls,
        raw: object,
    ) -> "AcceptanceContractReference":
        value = raw if isinstance(raw, Mapping) else {}
        return cls(
            contract_id=str(value.get("contract_id") or ""),
            version=str(value.get("version") or ""),
            digest=str(value.get("digest") or ""),
        )


def acceptance_contract_digest(acceptance: object) -> str:
    to_dict = getattr(acceptance, "to_dict", None)
    payload = to_dict() if callable(to_dict) else {}
    return hashlib.sha256(json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


def _runtime_string_tuple(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray)
    ):
        values = value
    else:
        values = ()
    return tuple(dict.fromkeys(
        str(item).strip()
        for item in values
        if str(item).strip()
    ))


def _runtime_mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


class DurabilityProfile(str, Enum):
    STRICT = "strict"
    BALANCED = "balanced"
    EPHEMERAL = "ephemeral"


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
class RuntimeRetryPolicy:
    """Bounded retry behavior for one task."""

    max_attempts: int = 1
    backoff_seconds: float = 0.0
    max_backoff_seconds: float = 30.0
    retry_on_failure: bool = False
    retry_on_timeout: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "max_attempts", max(1, int(self.max_attempts)))
        object.__setattr__(
            self, "backoff_seconds", max(0.0, float(self.backoff_seconds)))
        object.__setattr__(
            self,
            "max_backoff_seconds",
            max(self.backoff_seconds, float(self.max_backoff_seconds)),
        )

    def delay_for(self, attempt: int) -> float:
        if self.backoff_seconds <= 0:
            return 0.0
        return float(min(
            self.max_backoff_seconds,
            self.backoff_seconds * (2 ** max(0, attempt - 1)),
        ))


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


@dataclass(frozen=True)
class RuntimeTask:
    """Provider-neutral task submitted to a production runtime."""

    turn_id: str
    message: str
    application: ApplicationRequest
    images: tuple[ImageRef, ...] = ()
    tool_allowlist: Optional[tuple[str, ...]] = None
    reminder_ids: tuple[str, ...] = ()
    identity: RuntimeIdentity = dataclass_field(default_factory=RuntimeIdentity)
    attribution: UsageAttribution = dataclass_field(
        default_factory=UsageAttribution)
    harness_release: HarnessReleaseIdentity = dataclass_field(
        default_factory=HarnessReleaseIdentity)
    retry_policy: RuntimeRetryPolicy = dataclass_field(
        default_factory=RuntimeRetryPolicy)
    sandbox: RuntimeSandboxBinding = dataclass_field(
        default_factory=RuntimeSandboxBinding)
    deadline_at: Optional[float] = None
    resume_from: Optional[RuntimeCheckpointRef] = None
    metadata: Mapping[str, object] = dataclass_field(default_factory=dict)
    agent_contract: Optional["AgentContract"] = None
    task_id: str = ""
    business_task_id: str = ""
    runtime_execution_id: str = ""
    attribution_status: AttributionStatus | str = (
        AttributionStatus.UNATTRIBUTED)
    parent_task_id: str = ""
    root_task_id: str = ""
    origin_session_id: str = ""
    call_id: str = ""
    idempotency_key: str = ""
    creator: str = ""
    executor: str = ""
    input_refs: tuple[RuntimeCheckpointRef, ...] = ()
    continuation: Optional[TaskContinuation] = None
    phase: Optional[TaskPhaseDescriptor] = None
    cancel_mode: TaskCancelMode | str = TaskCancelMode.COOPERATIVE
    environment: Optional[EnvironmentInstance] = None
    workspace_id: str = ""
    execution_epoch: int = 0
    fence_token: str = ""
    environment_template_id: str = ""
    environment_template_version: str = ""
    environment_template_digest: str = ""
    dependency_lock_digest: str = ""
    base_snapshot_id: str = ""
    reset_generation: int = 0
    responsibility_manifest: Optional[RuntimeResponsibilityManifest] = None
    execution_topology: Optional[ExecutionTopology] = None
    capability_grant: Optional[TaskCapabilityGrant] = None
    display_name: str = ""
    not_before: Optional[float] = None
    priority: TaskPriority | str = TaskPriority.NORMAL
    selection: TaskSelectionConstraints = dataclass_field(
        default_factory=TaskSelectionConstraints)
    acceptance_ref: Optional[AcceptanceContractReference] = None
    resume_on_restart: bool = False

    def __post_init__(self) -> None:
        for name in (
            "task_id", "business_task_id", "runtime_execution_id",
            "parent_task_id", "root_task_id", "origin_session_id",
            "call_id", "idempotency_key", "creator", "executor",
            "workspace_id", "fence_token",
            "environment_template_id", "environment_template_version",
            "environment_template_digest", "dependency_lock_digest",
            "base_snapshot_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        legacy_task_id = self.task_id
        if self.runtime_execution_id:
            runtime_execution_id = self.runtime_execution_id
            business_task_id = (
                self.business_task_id or self.attribution.business_task_id)
        else:
            business_task_id = (
                self.business_task_id
                or self.attribution.business_task_id
                or legacy_task_id
            )
            runtime_execution_id = legacy_task_id
        object.__setattr__(self, "business_task_id", business_task_id)
        object.__setattr__(
            self, "runtime_execution_id", runtime_execution_id)
        object.__setattr__(
            self, "task_id", runtime_execution_id or legacy_task_id)
        object.__setattr__(
            self,
            "attribution_status",
            AttributionStatus(
                AttributionStatus.ATTRIBUTED
                if business_task_id else AttributionStatus.UNATTRIBUTED
            ),
        )
        object.__setattr__(self, "turn_id", str(self.turn_id or ""))
        object.__setattr__(self, "message", str(self.message or ""))
        object.__setattr__(self, "images", tuple(self.images or ()))
        if self.tool_allowlist is not None:
            object.__setattr__(
                self, "tool_allowlist", tuple(self.tool_allowlist))
        object.__setattr__(
            self, "reminder_ids", tuple(self.reminder_ids or ()))
        object.__setattr__(
            self,
            "deadline_at",
            float(self.deadline_at) if self.deadline_at is not None else None,
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        phase = self.phase
        if isinstance(phase, Mapping):
            phase = TaskPhaseDescriptor.from_dict(phase)
        if phase is not None and not isinstance(
            phase, TaskPhaseDescriptor):
            raise TypeError("RuntimeTask.phase 类型无效")
        object.__setattr__(self, "phase", phase)
        object.__setattr__(
            self,
            "display_name",
            str(
                self.display_name
                or self.metadata.get("display_name")
                or self.metadata.get("task_name")
                or ""
            ).strip(),
        )
        object.__setattr__(
            self,
            "priority",
            TaskPriority(
                self.priority
                or self.metadata.get("priority")
                or TaskPriority.NORMAL
            ),
        )
        selection = self.selection
        if not isinstance(selection, TaskSelectionConstraints):
            selection = TaskSelectionConstraints.from_mapping(selection)
        object.__setattr__(self, "selection", selection)
        not_before = (
            self.not_before
            if self.not_before is not None
            else self.metadata.get("not_before")
        )
        try:
            object.__setattr__(
                self,
                "not_before",
                max(0.0, float(str(not_before)))
                if not_before is not None else None,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("RuntimeTask.not_before 必须是时间戳") from exc
        if (
            self.acceptance_ref is not None
            and not isinstance(
                self.acceptance_ref, AcceptanceContractReference)
        ):
            object.__setattr__(
                self,
                "acceptance_ref",
                AcceptanceContractReference.from_mapping(
                    self.acceptance_ref),
            )
        object.__setattr__(
            self,
            "resume_on_restart",
            bool(
                self.resume_on_restart
                or self.metadata.get("resume_on_restart") is True
            ),
        )
        workspace_id = (
            self.workspace_id
            or str(self.metadata.get("workspace_id") or "")
        )
        metadata_project_id = str(
            self.metadata.get("project_id") or "")
        base_project_id = (
            stable_project_id(
                workspace_id or ".",
                metadata_project_id,
            )
            if metadata_project_id or workspace_id else ""
        )
        explicit_project_id = (
            stable_project_id(
                workspace_id or ".",
                self.attribution.project_id,
            )
            if self.attribution.project_id else ""
        )
        object.__setattr__(
            self,
            "attribution",
            UsageAttribution(
                principal_id=self.identity.principal_id,
                tenant_id=self.identity.tenant_id,
                organization_id=self.identity.organization_id,
                project_id=base_project_id,
                workspace_id=workspace_id,
                agent_id=str(
                    self.metadata.get("agent_id")
                    or self.metadata.get("agent_definition")
                    or ""
                ),
                workload_id=str(
                    self.metadata.get("workload_id") or ""),
                task_id=business_task_id,
                task_type=str(
                    self.metadata.get("task_type") or ""),
                business_task_id=business_task_id,
                runtime_execution_id=runtime_execution_id,
                attribution_status=(
                    AttributionStatus.ATTRIBUTED
                    if business_task_id
                    else AttributionStatus.UNATTRIBUTED
                ),
            ).merged(
                project_id=explicit_project_id,
                workspace_id=self.attribution.workspace_id,
                agent_id=self.attribution.agent_id,
                workload_id=self.attribution.workload_id,
                task_id=self.attribution.task_id,
                task_type=self.attribution.task_type,
                business_task_id=(
                    business_task_id or self.attribution.business_task_id),
                runtime_execution_id=(
                    runtime_execution_id
                    or self.attribution.runtime_execution_id),
                attribution_status=(
                    AttributionStatus.ATTRIBUTED
                    if business_task_id
                    else AttributionStatus.UNATTRIBUTED
                ),
            ),
        )
        object.__setattr__(
            self, "input_refs", tuple(self.input_refs or ()))
        object.__setattr__(self, "cancel_mode", TaskCancelMode(self.cancel_mode))
        object.__setattr__(
            self, "execution_epoch", max(0, int(self.execution_epoch)))
        object.__setattr__(
            self, "reset_generation", max(0, int(self.reset_generation)))
        topology = self.execution_topology or (
            self.responsibility_manifest.topology
            if self.responsibility_manifest is not None
            else ExecutionTopology(
                metadata={"source": "RuntimeTask.default"})
        )
        responsibility = self.responsibility_manifest or (
            RuntimeResponsibilityManifest(
                harness_version=(
                    self.harness_release.release_hash
                    or self.harness_release.release_id),
                runtime_version=str(
                    self.harness_release.metadata.get(
                        "runtime_version", "")),
                topology=topology,
            )
        )
        object.__setattr__(self, "execution_topology", topology)
        object.__setattr__(
            self, "responsibility_manifest", responsibility)
        if self.environment is not None:
            environment_metadata = self.environment.metadata
            for field_name, metadata_key in (
                ("workspace_id", "workspace_id"),
                ("environment_template_id", "template_id"),
                ("environment_template_version", "template_version"),
                ("environment_template_digest", "template_digest"),
                ("dependency_lock_digest", "dependency_lock_digest"),
                ("base_snapshot_id", "base_snapshot_id"),
            ):
                if not getattr(self, field_name):
                    object.__setattr__(
                        self,
                        field_name,
                        str(environment_metadata.get(metadata_key) or ""),
                    )
            if not self.reset_generation:
                object.__setattr__(
                    self,
                    "reset_generation",
                    max(0, int(str(
                        environment_metadata.get(
                            "reset_generation") or 0))),
                )
            contract = self.sandbox.environment_contract(
                Path(self.environment.workspace_root))
            if (
                self.environment.contract_digest
                and self.environment.contract_digest != contract.digest
            ):
                raise ValueError(
                    "RuntimeTask.environment 与 Sandbox Contract digest 不一致")
        if self.root_task_id and self.parent_task_id and not self.task_id:
            raise ValueError("有父子关系的 RuntimeTask 必须提供 task_id")
        if self.agent_contract is not None:
            if self.agent_contract.intent != self.application:
                raise ValueError(
                    "RuntimeTask.application 与 AgentContract.intent 不一致")
            if self.agent_contract.principal != self.identity:
                raise ValueError(
                    "RuntimeTask.identity 与 AgentContract.principal 不一致")
            if self.agent_contract.sandbox != self.sandbox:
                raise ValueError(
                    "RuntimeTask.sandbox 与 AgentContract.sandbox 不一致")
            if self.agent_contract.harness_release != self.harness_release:
                raise ValueError(
                    "RuntimeTask.harness_release 与 "
                    "AgentContract.harness_release 不一致")
            contract_tools = self.agent_contract.authority.allowed_tools
            if (
                contract_tools is not None
                and frozenset(self.tool_allowlist or ())
                != frozenset(contract_tools)
            ):
                raise ValueError(
                    "RuntimeTask.tool_allowlist 与 "
                    "AgentContract.authority.allowed_tools 不一致")

    @property
    def budget(self) -> TaskBudget:
        return self.application.budget

    @property
    def contract(self) -> "AgentContract":
        if self.agent_contract is None:
            raise RuntimeError("RuntimeTask 未绑定 AgentContract")
        return self.agent_contract


@dataclass(frozen=True)
class TaskSubmission:
    """Async API envelope around a RuntimeTask.

    The execution payload remains RuntimeTask.application. ``acceptance_ref``
    identifies that existing AcceptanceContract and never duplicates criteria.
    """

    name: str
    task: RuntimeTask
    acceptance_ref: AcceptanceContractReference
    not_before: Optional[float] = None
    priority: TaskPriority | str = TaskPriority.NORMAL
    selection: TaskSelectionConstraints = dataclass_field(
        default_factory=TaskSelectionConstraints)
    session_id: str = ""
    resume_on_restart: bool = False
    metadata: Mapping[str, object] = dataclass_field(default_factory=dict)

    def __post_init__(self) -> None:
        name = " ".join(str(self.name or "").split())
        if not name:
            raise ValueError("TaskSubmission.name 不能为空")
        object.__setattr__(self, "name", name)
        if not isinstance(self.task, RuntimeTask):
            raise TypeError("TaskSubmission.task 必须是 RuntimeTask")
        if not isinstance(
            self.acceptance_ref, AcceptanceContractReference):
            raise TypeError(
                "TaskSubmission.acceptance_ref 必须是 "
                "AcceptanceContractReference")
        object.__setattr__(self, "priority", TaskPriority(self.priority))
        selection = self.selection
        if not isinstance(selection, TaskSelectionConstraints):
            selection = TaskSelectionConstraints.from_mapping(selection)
        object.__setattr__(self, "selection", selection)
        object.__setattr__(
            self, "session_id", str(self.session_id or "").strip())
        object.__setattr__(
            self, "resume_on_restart", bool(self.resume_on_restart))
        if self.not_before is not None:
            object.__setattr__(
                self, "not_before", max(0.0, float(self.not_before)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        expected_digest = acceptance_contract_digest(
            self.task.application.acceptance)
        if (
            self.acceptance_ref.digest
            and self.acceptance_ref.digest != expected_digest
        ):
            raise ValueError(
                "TaskSubmission.acceptance_ref digest 与 "
                "RuntimeTask.application.acceptance 不一致")

    def to_runtime_task(self) -> RuntimeTask:
        if (
            self.session_id
            and self.task.origin_session_id
            and self.session_id != self.task.origin_session_id
        ):
            raise ValueError(
                "TaskSubmission.session_id 与 RuntimeTask.origin_session_id "
                "不一致")
        if (
            self.task.not_before is not None
            and self.not_before is not None
            and self.task.not_before != self.not_before
        ):
            raise ValueError(
                "TaskSubmission.not_before 与 RuntimeTask.not_before 不一致")
        return replace(
            self.task,
            display_name=self.name,
            not_before=(
                self.not_before
                if self.not_before is not None
                else self.task.not_before),
            priority=self.priority,
            selection=self.selection,
            acceptance_ref=self.acceptance_ref,
            resume_on_restart=self.resume_on_restart,
            origin_session_id=(
                self.session_id or self.task.origin_session_id),
            metadata={
                **dict(self.task.metadata),
                "task_submission": self.to_dict(),
            },
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "task_id": self.task.task_id,
            "task": {
                "turn_id": self.task.turn_id,
                "task_id": self.task.task_id,
                "business_task_id": self.task.business_task_id,
                "runtime_execution_id": self.task.runtime_execution_id,
                "origin_session_id": self.task.origin_session_id,
                "idempotency_key": self.task.idempotency_key,
            },
            "acceptance_ref": self.acceptance_ref.to_dict(),
            "not_before": self.not_before,
            "priority": TaskPriority(self.priority).value,
            "selection": self.selection.to_dict(),
            "session_id": self.session_id,
            "resume_on_restart": self.resume_on_restart,
            "metadata": dict(self.metadata),
        }


class RuntimeTaskHandle(Protocol):
    """Control surface returned by a runtime after task submission."""

    @property
    def task_id(self) -> str: ...

    @property
    def turn_id(self) -> str: ...

    @property
    def state(self) -> RuntimeTaskState: ...

    @property
    def done(self) -> bool: ...

    async def wait(self) -> str: ...

    async def cancel(self) -> None: ...

    async def pause(self) -> bool: ...

    async def resume(self) -> bool: ...


class RuntimeTaskExecutorPort(Protocol):
    """Harness operation executed by a production runtime."""

    async def execute(self, task: RuntimeTask) -> str: ...


@runtime_checkable
class RuntimeTaskRecoveryContextPort(Protocol):
    """Executor-owned binding required before recovery preflight."""

    def bind_recovery_context(self, task: RuntimeTask) -> None: ...

    def clear_recovery_context(self) -> None: ...


class RuntimeRecoveryProbePort(Protocol):
    """Checks that the restored task can execute its next safe step."""

    async def probe(
        self,
        task: RuntimeTask,
        state: RuntimeTaskState,
    ) -> Mapping[str, object]: ...


class RuntimeTaskRuntimePort(Protocol):
    """Task/state boundary between Harness orchestration and execution."""

    def submit(
        self,
        task: RuntimeTask,
        executor: RuntimeTaskExecutorPort,
    ) -> RuntimeTaskHandle: ...

    def submit_submission(
        self,
        submission: "TaskSubmission",
        executor: RuntimeTaskExecutorPort,
    ) -> RuntimeTaskHandle: ...

    async def cancel(self, task_id: str) -> bool: ...

    async def pause(self, task_id: str) -> bool: ...

    async def resume(self, task_id: str) -> bool: ...

    async def recover(
        self,
        task_id: str,
        executor: RuntimeTaskExecutorPort,
        *,
        fence: ExecutionFence | None = None,
    ) -> RuntimeTaskHandle: ...

    async def recover_from_bundle(
        self,
        bundle_id: str,
        executor: RuntimeTaskExecutorPort,
        *,
        fence: ExecutionFence | None = None,
    ) -> RuntimeTaskHandle: ...

    async def recover_latest_from_bundle(
        self,
        task_id: str,
        executor: RuntimeTaskExecutorPort,
        *,
        fence: ExecutionFence | None = None,
    ) -> RuntimeTaskHandle: ...

    def inspect(self, task_id: str) -> RuntimeTaskState: ...

    def state_ref(self, task_id: str) -> RuntimeStateRef: ...

    def checkpoint(self, task_id: str) -> Optional[RuntimeCheckpointRef]: ...

    def record_checkpoint(
        self,
        task_id: str,
        checkpoint: RuntimeCheckpointRef,
    ) -> RuntimeTaskState: ...

    def request_checkpoint(
        self,
        task_id: str,
        trigger: CheckpointTrigger | str,
        *,
        reason: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> RuntimeCheckpointRef | None: ...

    def checkpoint_metrics_summary(
        self,
        task_id: str,
    ) -> CheckpointMetricsSummary: ...

    def incremental_checkpoint_decision(
        self,
        task_id: str,
    ) -> IncrementalCheckpointDecision: ...

    def prune_recovery_bundles(
        self,
        task_id: str,
        policy: CheckpointRetentionPolicy | None = None,
    ) -> CheckpointPruneResult: ...

    def record_waiting(
        self,
        task_id: str,
        condition: WaitCondition,
    ) -> RuntimeTaskState: ...

    def record_resumed(self, task_id: str) -> RuntimeTaskState: ...

    def record_event(
        self,
        task_id: str,
        payload: Mapping[str, object],
        *,
        event_type: str = "",
        event_id: str = "",
        publish_notification: bool = True,
        increment_state_sequence: bool = True,
    ) -> TaskEventCursor: ...

    def record_task_phase(
        self,
        task_id: str,
        phase: TaskPhaseDescriptor | Mapping[str, object],
        *,
        event_id: str = "",
        event_type: str = "task_phase",
        payload: Mapping[str, object] | None = None,
        publish_notification: bool = True,
    ) -> RuntimeTaskState: ...

    def record_progress(
        self,
        task_id: str,
        payload: Mapping[str, object],
        *,
        event_type: str = "task_progress",
        key: str = "",
    ) -> int: ...

    def flush_progress(self, task_id: str = "") -> int: ...

    def read_events(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1_000,
    ) -> Sequence[Mapping[str, object]]: ...

    def verify_events(self, task_id: str) -> EventLogIntegrityResult: ...

    def compact_events(
        self,
        task_id: str,
        policy: TaskEventRetentionPolicy | None = None,
    ) -> TaskEventCompactionResult: ...

    def attach(self, task_id: str) -> TaskAttachment: ...

    def record_result(
        self,
        task_id: str,
        result: TaskResultLocation,
    ) -> RuntimeTaskState: ...

    def record_routing_state(
        self,
        task_id: str,
        routing_state: RoutingTaskState,
    ) -> RuntimeTaskState: ...

    def record_side_effect(
        self,
        task_id: str,
        side_effect: TaskSideEffectRecord,
    ) -> RuntimeTaskState: ...

    def update_side_effect(
        self,
        task_id: str,
        effect_id: str,
        status: SideEffectStatus | str,
        *,
        compensation: str = "",
        external_object_id: str = "",
        external_object_type: str = "",
        external_system: str = "",
        idempotency_capability: (
            SideEffectIdempotencyCapability | str | None) = None,
        idempotency_scope: str = "",
        capability_verified_at: float | None = None,
        submission_certainty: (
            SideEffectSubmissionCertainty | str | None) = None,
        provider_receipt_id: str = "",
        provider_receipt_digest: str = "",
        pre_effect_checkpoint_id: str = "",
        post_effect_checkpoint_id: str = "",
        commit_phase: SideEffectCommitPhase | str | None = None,
        authoritative_query: Mapping[str, object] | None = None,
        authoritative_result: Mapping[str, object] | None = None,
        evidence: Mapping[str, object] | None = None,
        preflight: Mapping[str, object] | None = None,
    ) -> RuntimeTaskState: ...

    def record_continuation(
        self,
        task_id: str,
        continuation: TaskContinuation,
    ) -> RuntimeTaskState: ...

    async def heartbeat(self, task_id: str) -> RuntimeTaskState: ...

    def validate_execution_fence(
        self,
        task_id: str,
        *,
        execution_epoch: int,
        fence_token: str,
        workspace_id: str = "",
    ) -> bool: ...


@runtime_checkable
class TaskStatePartitionStorePort(Protocol):
    """Per-task transactional adapter for multi-replica state stores."""

    def load(
        self,
        task_id: str,
    ) -> tuple["RuntimeTask", "RuntimeTaskState"] | None: ...

    def compare_and_commit(
        self,
        task_id: str,
        *,
        expected_sequence: int,
        task: "RuntimeTask",
        state: "RuntimeTaskState",
        execution_epoch: int = 0,
        fence_token: str = "",
    ) -> bool: ...

    def delete(self, task_id: str, *, expected_sequence: int) -> bool: ...


class RuntimeContinuationPort(Protocol):
    """Restore semantic task state from a durable checkpoint."""

    def resume(
        self,
        checkpoint: RuntimeCheckpointRef,
        *,
        continuation: Optional[TaskContinuation] = None,
    ) -> "RuntimeContinuationResult": ...


@dataclass(frozen=True)
class RuntimeContinuationResult:
    """Content-light outcome of applying one continuation checkpoint."""

    checkpoint_id: str
    session_id: str = ""
    turn_id: str = ""
    history_messages: int = 0
    compact_checkpoint_id: str = ""
    working_context_entries: int = 0
    stale_files: tuple[str, ...] = ()
    memory_ids: tuple[str, ...] = ()
    workspace_refresh_pending: bool = True
    state: Optional[RuntimeTaskState] = None
    state_bundle_id: str = ""
    continuation: Optional[TaskContinuation] = None
    recovery_decision: Optional[TaskRecoveryDecision] = None


class RuntimeResourcePort(Protocol):
    """One long-lived runtime resource with idempotent closure."""

    @property
    def resource_name(self) -> str: ...

    async def close(self) -> None: ...


class RuntimeResourceRegistryPort(Protocol):
    """Unified ownership for runtime-scoped long-lived resources."""

    def register(self, resource: RuntimeResourcePort) -> None: ...

    async def close_all(self) -> tuple[str, ...]: ...


class HarnessTurnControlPort(Protocol):
    """Semantic Harness controls consumed by the runtime-facing facade."""

    @property
    def bus(self) -> EventBus: ...

    @property
    def workspace_root(self) -> Path: ...

    @property
    def tool_names(self) -> Sequence[str]: ...

    @property
    def shell_jobs(self) -> object | None: ...

    @property
    def current_action_id(self) -> str: ...

    def bind_session(self, session_id: Optional[str]) -> None: ...

    def bind_call_context(
        self,
        call_id: str,
        *,
        task_id: str = "",
        business_task_id: str = "",
        runtime_execution_id: str = "",
        parent_task_id: str = "",
    ) -> None: ...

    def bind_runtime_identity(self, identity: RuntimeIdentity) -> None: ...

    def bind_environment(
        self,
        environment: Optional[EnvironmentInstance],
    ) -> None: ...

    def validate_harness_release(
        self,
        release: HarnessReleaseIdentity,
    ) -> None: ...

    def set_acceptance_evaluator(
        self,
        evaluator: object | None,
    ) -> None: ...

    def set_verification_ports(
        self,
        ports: object | None,
    ) -> None: ...

    def set_control_plane(
        self,
        control_plane: object | None,
    ) -> None: ...

    def set_runtime_snapshot_provider(
        self,
        provider: Optional[Callable[[RuntimeSnapshot], RuntimeSnapshot]],
    ) -> None: ...

    def restore_model_routing_state(
        self,
        state: RoutingTaskState | Mapping[str, object],
    ) -> None: ...

    def set_routing_state_sink(
        self,
        sink: Optional[
            Callable[[RoutingTaskState], object]
        ],
    ) -> None: ...

    def set_evidence_lifecycle_store(self, store: object | None) -> None: ...

    def validate_sandbox_binding(
        self,
        binding: RuntimeSandboxBinding,
        environment: Optional[EnvironmentInstance] = None,
    ) -> None: ...

    async def run_turn(
        self,
        user_input: str,
        images: Optional[list[ImageRef]] = None,
        *,
        turn_id: Optional[str] = None,
        tool_allowlist: Optional[list[str]] = None,
        reminder_ids: Optional[Sequence[str]] = None,
        application_request: Optional[ApplicationRequest] = None,
        agent_contract: Optional["AgentContract"] = None,
    ) -> str: ...

    def submit_steering(self, item: SteeringInput | str) -> None: ...

    def drain_steering(self) -> list[SteeringInput | str]: ...

    def abort_current_turn(self, reason: str = "用户中止") -> None: ...

    def interrupt_current_action(
        self,
        reason: str = "用户中断当前 Action",
    ) -> None: ...

    async def close_runtime_resources(self) -> None: ...


@dataclass(frozen=True)
class RuntimeSnapshot:
    """一轮查询的不可变运行时快照（AppState 的窄化替代）。"""

    session_id: Optional[str] = None
    turn_id: Optional[str] = None
    run_mode: RunMode = RunMode.REPL
    permission_mode: PermissionMode = PermissionMode.DEFAULT
    features: FrozenSet[str] = frozenset()
    disabled_tools: FrozenSet[str] = frozenset()
    alive_mcp_servers: FrozenSet[str] = frozenset()
    mcp_health_known: bool = False
    tool_allowlist: Optional[FrozenSet[str]] = None
    mcp_allowlist: Optional[FrozenSet[str]] = None
    # Organization-level allow/deny patterns are separate from a Skill's
    # temporary allowlist. The tool pool applies them before advertising a
    # schema, so hiding a tool and denying its execution cannot drift apart.
    managed_tool_allowlist: Optional[FrozenSet[str]] = None
    managed_tool_denylist: Optional[FrozenSet[str]] = None
    workspace_id: str = ""
    execution_epoch: int = 0
    fence_token: str = ""
    environment_template_id: str = ""
    environment_template_version: str = ""
    environment_template_digest: str = ""
    dependency_lock_digest: str = ""
    base_snapshot_id: str = ""
    reset_generation: int = 0
    capability_grant: Optional[TaskCapabilityGrant] = None
    execution_fence_validator: Optional[
        Callable[[str, int, str, str], bool]
    ] = dataclass_field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_mode", RunMode(self.run_mode))
        object.__setattr__(
            self, "permission_mode", PermissionMode(self.permission_mode))
        object.__setattr__(self, "features", frozenset(self.features or ()))
        object.__setattr__(
            self, "disabled_tools", frozenset(self.disabled_tools or ()))
        object.__setattr__(
            self, "alive_mcp_servers",
            frozenset(self.alive_mcp_servers or ()))
        if self.tool_allowlist is not None:
            object.__setattr__(
                self, "tool_allowlist", frozenset(self.tool_allowlist))
        if self.mcp_allowlist is not None:
            object.__setattr__(
                self, "mcp_allowlist", frozenset(self.mcp_allowlist))
        if self.managed_tool_allowlist is not None:
            object.__setattr__(
                self, "managed_tool_allowlist",
                frozenset(self.managed_tool_allowlist))
        if self.managed_tool_denylist is not None:
            object.__setattr__(
                self, "managed_tool_denylist",
                frozenset(self.managed_tool_denylist))
        object.__setattr__(
            self, "workspace_id", str(self.workspace_id or "").strip())
        object.__setattr__(
            self, "fence_token", str(self.fence_token or "").strip())
        object.__setattr__(
            self, "execution_epoch", max(0, int(self.execution_epoch)))
        object.__setattr__(
            self,
            "environment_template_id",
            str(self.environment_template_id or "").strip(),
        )
        object.__setattr__(
            self,
            "environment_template_version",
            str(self.environment_template_version or "").strip(),
        )
        object.__setattr__(
            self,
            "environment_template_digest",
            str(self.environment_template_digest or "").strip(),
        )
        object.__setattr__(
            self,
            "dependency_lock_digest",
            str(self.dependency_lock_digest or "").strip(),
        )
        object.__setattr__(
            self, "base_snapshot_id", str(self.base_snapshot_id or "").strip())
        object.__setattr__(
            self, "reset_generation", max(0, int(self.reset_generation)))


@dataclass(frozen=True)
class ArtifactIdentity:
    """Content-addressed artifact/version identity."""

    kind: str
    id: str
    version: str = ""
    digest: str = ""
    required: bool = True
    expected_digest: str = ""
    metadata: Mapping[str, object] = dataclass_field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", str(self.kind or "").strip())
        object.__setattr__(self, "id", str(self.id or "").strip())
        object.__setattr__(self, "version", str(self.version or "").strip())
        object.__setattr__(self, "digest", str(self.digest or "").strip())
        object.__setattr__(
            self, "expected_digest",
            str(self.expected_digest or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def artifact_id(self) -> str:
        return self.id


__all__ = [
    "AcceptanceContractReference",
    "ArtifactIdentity",
    "HarnessReleaseIdentity",
    "HarnessTurnControlPort",
    "PermissionMode",
    "RunMode",
    "RUNTIME_RELEASE_SCHEMA_VERSION",
    "TASK_STATUS_TRANSITIONS",
    "RuntimeCheckpointRef",
    "RuntimeContinuationPort",
    "RuntimeContinuationResult",
    "RuntimeLease",
    "RuntimeIdentity",
    "RuntimeRetryPolicy",
    "RuntimeResourcePort",
    "RuntimeResourceRegistryPort",
    "RuntimeSandboxBinding",
    "RuntimeReleaseManifest",
    "RuntimeSnapshot",
    "RuntimeStateRef",
    "DurabilityProfile",
    "RuntimeTask",
    "RuntimeTaskExecutorPort",
    "RuntimeTaskRecoveryContextPort",
    "RuntimeRecoveryProbePort",
    "RuntimeTaskHandle",
    "RuntimeTaskRuntimePort",
    "RuntimeTaskState",
    "RuntimeTaskStatus",
    "RuntimeTaskTransitionError",
    "TaskPriority",
    "TaskSelectionConstraints",
    "TaskSubmission",
    "TaskStatePartitionStorePort",
    "TaskRecoveryBundle",
    "validate_task_status_transition",
    "acceptance_contract_digest",
]
