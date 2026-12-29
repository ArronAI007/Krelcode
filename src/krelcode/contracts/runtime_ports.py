"""Runtime task, continuation and resource port protocols."""

from __future__ import annotations

from dataclasses import dataclass, field as dataclass_field
from pathlib import Path
from typing import Callable, FrozenSet, Mapping, Optional, Protocol, runtime_checkable, Sequence
from ..core.events import EventBus
from ..core.messages import ImageRef, SteeringInput
from .application import ApplicationRequest
from .execution_fence import ExecutionFence
from .gateway_routing_policy import RoutingTaskState
from .checkpoint import CheckpointMetricsSummary, CheckpointPruneResult, CheckpointRetentionPolicy, CheckpointTrigger, IncrementalCheckpointDecision
from .isolation import TaskCapabilityGrant
from .environment import EnvironmentInstance
from .plan_control import PlanControl
from .identity import HarnessReleaseIdentity, RuntimeIdentity, RuntimeSandboxBinding
from .loop import WaitCondition
from .task_lifecycle import EventLogIntegrityResult, TaskEventCompactionResult, TaskEventRetentionPolicy
from krelcode.contracts.task_lifecycle import TaskContinuation, TaskEventCursor, TaskRecoveryDecision, TaskResultLocation
from krelcode.contracts.task_attachment import TaskAttachment
from krelcode.contracts.side_effects import SideEffectCommitPhase, SideEffectIdempotencyCapability, SideEffectStatus, SideEffectSubmissionCertainty, TaskSideEffectRecord
from .task_phase import TaskPhaseDescriptor

from .agent import AgentContract
from krelcode.contracts.runtime_state import (
    RuntimeCheckpointRef,
    RuntimeStateRef,
    RuntimeTaskState,
)
from krelcode.contracts.runtime_task import (
    PermissionMode,
    RunMode,
    RuntimeTask,
    TaskSubmission,
)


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
        priority: str = "",
        scheduling_class: str = "",
        idempotency_key: str = "",
    ) -> None: ...

    def bind_runtime_identity(self, identity: RuntimeIdentity) -> None: ...

    def bind_environment(
        self,
        environment: Optional[EnvironmentInstance],
    ) -> None: ...

    def plan_control(self) -> "PlanControl | None": ...

    def store_plan_control(self, control: "PlanControl") -> None: ...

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


class ExecutionFenceValidatorPort(Protocol):
    """Host contract for validating a live execution fence before side effects."""

    def __call__(
        self,
        task_id: str,
        *,
        execution_epoch: int,
        fence_token: str,
        workspace_id: str = "",
    ) -> bool: ...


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
        ExecutionFenceValidatorPort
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
