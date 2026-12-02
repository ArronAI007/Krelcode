"""Agent 执行推进层的统一门面。

外层（会话控制、headless、未来 API）通过 AgentRuntime 启动/停止任务、
提交 steering、运行单次 prompt，并在结束时统一释放后台资源。它不负责
终端渲染、斜杠命令或依赖装配；那些边界分别属于 UI、session 和 app。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from pathlib import Path
from typing import Awaitable, Callable, Mapping, Optional, Protocol, Sequence, cast

from krelcode.core.events import (
    AgentEvent,
    CompactCheckpointCreated,
    ContextCheckpointCreated,
    EventBus,
    LoopPhaseChanged,
    RunStarted,
    TaskStateChanged,
)
from krelcode.contracts.loop import WaitCondition, WaitKind
from krelcode.core.messages import ImageRef, SteeringInput
from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.capacity import (
    CapacityResourceSnapshot,
    CapacitySnapshot,
    TaskReadyTimeline,
)
from krelcode.contracts.checkpoint import (
    CheckpointMetricsSummary,
    CheckpointPruneResult,
    CheckpointRetentionPolicy,
    CheckpointTrigger,
    IncrementalCheckpointDecision,
)
from krelcode.contracts.architecture import ResourceKind, ResourceRef
from krelcode.contracts.agent import AgentContract
from krelcode.contracts.acceptance import AcceptanceEvaluatorPort
from krelcode.contracts.environment import EnvironmentInstance, EnvironmentRuntimePort
from krelcode.contracts.environment_runtime import EnvironmentLease, EnvironmentLifecyclePort
from krelcode.contracts.governance import ControlPlanePort
from krelcode.contracts.runtime import (
    HarnessTurnControlPort, RuntimeCheckpointRef, HarnessReleaseIdentity,
    RuntimeIdentity, RuntimeSnapshot, RuntimeResourceRegistryPort,
    RuntimeStateRef, RuntimeTaskRuntimePort, RuntimeContinuationPort,
    RuntimeRetryPolicy, RuntimeSandboxBinding, RuntimeTaskState,
)
from krelcode.contracts.gateway_routing_policy import RoutingTaskState
from krelcode.contracts.task_session_binding import (
    TaskSessionBinding,
    TaskSessionBindingStorePort,
)
from krelcode.contracts.business_document import (
    BusinessDocument,
    BusinessDocumentMigration,
    BusinessDocumentPatch,
    BusinessDocumentSchema,
    BusinessDocumentStorePort,
)
from krelcode.contracts.session_commit import (
    SessionCommitEnvelopeStorePort,
    SessionCommitRequest,
)
from krelcode.contracts.task_phase import (
    TaskPhaseDescriptor,
    TaskPhaseStatus,
)
from krelcode.contracts.tool_invocation import (
    ModelToolDispatch,
    ToolInvocationStatus,
)
from krelcode.contracts.state_objects import CrossStoreCommitResult
from krelcode.contracts.task_lifecycle import (
    EventLogIntegrityResult,
    SideEffectStatus,
    SideEffectSubmissionCertainty,
    TaskAttachment,
    TaskCancelMode,
    TaskContinuation,
    TaskEventCursor,
    TaskEventCompactionResult,
    TaskEventRetentionPolicy,
)
from krelcode.contracts.workspace_runtime import ProjectWorkspaceStorePort
from krelcode.contracts.workspace_storage import (
    WorkspaceBackendKind,
    WorkspaceMaterializationResult,
    WorkspaceStorageDecision,
    WorkspaceStorageRequirement,
    WorkspaceView,
)
from krelcode.contracts.waiting import (
    WaitExecutionHandlerPort,
    WaitExecutionPolicy,
    WaitExecutionStrategy,
    WaitRecord,
    WaitRecordStorePort,
    WaitSuspendResult,
    WakeEvent,
    WakeInboxPort,
)
from krelcode.contracts.external_state import ExternalObjectRef
from krelcode.contracts.model_phase import (
    ModelAttemptLimitExceeded,
    ModelPhaseRecord,
    ModelPhaseStatus,
)
from krelcode.contracts.hitl_metrics import HITLMetricsSnapshot
from krelcode.contracts.approval_wake import ApprovalWakePayload
from krelcode.contracts.tool import DurableToolOperation, SideEffectKind
from krelcode.contracts.tool_execution import ToolExecutionResult
from krelcode.runtime.execution.session_commit import (
    SessionCommitService,
    SessionTaskRuntimePort,
)
from krelcode.runtime.state_consistency import (
    DurableCrossStoreCommitCoordinator,
)
from krelcode.contracts.verification import VerificationLevel, VerifierPort
from krelcode.agent.turn.loop import AgentLoop
from krelcode.agent.turn.query import QueryEngine, QuerySession
from krelcode.agent.turn.query_executor import LoopTurnExecutor
from krelcode.agent.turn.runtime_adapter import (
    AsyncCloseResource,
    InlineRuntimeResourceRegistry,
    as_turn_control,
)
from krelcode.agent.turn.steering_control import (
    interrupt_action,
    record_directive_event,
    submit_task_directive,
)
from krelcode.agent.turn.side_effect_runtime import record_side_effect_event
from krelcode.agent.turn.environment_runtime import EnvironmentRuntimeMixin
from krelcode.agent.turn.runtime_environment_query import EnvironmentQueryMixin
from krelcode.agent.turn.wait_projection import (
    record_wait_record,
    resolve_wait_record,
)
from krelcode.agent.turn.runtime_control_adapters import (
    RuntimeControlPorts,
    build_runtime_control_ports,
)
from krelcode.agent.turn.wait_executor import WaitRecordExecutor
from krelcode.runtime.execution.hitl_metrics import build_hitl_metrics
from krelcode.agent.turn.wait_resume import ResumeProbe, WaitResumeVerifier


class _SubagentRuntimePort(Protocol):
    async def shutdown(self) -> None: ...


class _MCPSupervisorPort(Protocol):
    def status(self) -> Sequence[Mapping[str, object]]: ...
    async def close_all(self) -> None: ...


class _ShellJobsRuntimePort(Protocol):
    async def shutdown(self) -> None: ...


class HarnessRuntimeFacade(EnvironmentRuntimeMixin, EnvironmentQueryMixin):
    """Runtime-facing facade for one semantic Agent session.

    Physical task scheduling and leases live in ``RuntimeTaskRuntimePort``
    implementations such as ``LocalTaskRuntime``.  This facade only translates
    Harness controls and Query events to the runtime boundary.
    """

    environment_template_registry: Optional[object] = None
    state_object_catalog: Optional[object] = None
    project_semantic_graph: Optional[object] = None
    derived_index_store: Optional[object] = None
    object_reference_registry: Optional[object] = None
    durable_execution_metrics_store: Optional[object] = None
    shared_workspace_cache: Optional[object] = None
    workspace_storage_policy: Optional[object] = None
    workspace_deployment_profile: Optional[object] = None
    workspace_view_resolver: Optional[object] = None
    workspace_materializer: Optional[object] = None
    workspace_fencing_metrics_store: Optional[object] = None
    workspace_publication_service: Optional[object] = None
    storage_lifecycle_registry: Optional[object] = None
    storage_lifecycle_reaper: Optional[object] = None
    storage_lifecycle_metrics_store: Optional[object] = None
    cost_ledger: Optional[object] = None
    task_cost_ledger: Optional[object] = None
    approval_case_store: Optional[object] = None
    approval_consumption_store: Optional[object] = None
    release_control: Optional[object] = None
    release_control_store: Optional[object] = None
    release_rollback: Optional[object] = None

    def __init__(
        self,
        loop: AgentLoop | HarnessTurnControlPort,
        *,
        subagents: Optional[_SubagentRuntimePort] = None,
        mcp_supervisor: Optional[_MCPSupervisorPort] = None,
        mcp_reload: Optional[Callable[[], Awaitable[Sequence[str]]]] = None,
        shell_jobs: Optional[_ShellJobsRuntimePort] = None,
        acceptance_evaluator: Optional[AcceptanceEvaluatorPort] = None,
        verification_ports: Optional[
            Mapping[VerificationLevel | str, VerifierPort]
        ] = None,
        control_plane: Optional[ControlPlanePort] = None,
        task_runtime: Optional[RuntimeTaskRuntimePort] = None,
        resource_registry: Optional[RuntimeResourceRegistryPort] = None,
        strict_application_request: bool = False,
        runtime_identity: Optional[RuntimeIdentity] = None,
        harness_release: Optional[HarnessReleaseIdentity] = None,
        retry_policy: Optional[RuntimeRetryPolicy] = None,
        sandbox_binding: Optional[RuntimeSandboxBinding] = None,
        continuation: Optional[RuntimeContinuationPort] = None,
        environment_runtime: Optional[EnvironmentRuntimePort] = None,
        environment_lifecycle: Optional[EnvironmentLifecyclePort] = None,
        environment_pool: Optional[object] = None,
        environment_reaper: Optional[object] = None,
        workspace_store: Optional[ProjectWorkspaceStorePort] = None,
        affinity_store: Optional[object] = None,
        workspace_retention_reaper: Optional[object] = None,
        workspace_mount_port: Optional[object] = None,
        wait_store: Optional[WaitRecordStorePort] = None,
        wait_policy: Optional[WaitExecutionPolicy] = None,
        wake_inbox: Optional[WakeInboxPort] = None,
        wait_executor_interval_seconds: float = 1.0,
        data_plane_port: Optional[object] = None,
        suspend_checker: Optional[Callable[[str], tuple[str, ...]]] = None,
        approval_resolver: Optional[
            Callable[[str, str, str], bool]
        ] = None,
        user_input_resolver: Optional[
            Callable[[str, str, str, str], bool]
        ] = None,
        approval_case_store: Optional[object] = None,
        approval_consumption_store: Optional[object] = None,
        task_session_bindings: TaskSessionBindingStorePort | None = None,
        business_documents: BusinessDocumentStorePort | None = None,
        max_model_phase_restarts: int = 3,
        evidence_lifecycle_store: object | None = None,
        release_control: Optional[object] = None,
        release_control_store: Optional[object] = None,
    ) -> None:
        self._turn = as_turn_control(loop)
        self.subagents = subagents
        self.mcp_supervisor = mcp_supervisor
        self.mcp_reload = mcp_reload
        self.shell_jobs = (
            shell_jobs
            if shell_jobs is not None
            else cast(Optional[_ShellJobsRuntimePort], self._turn.shell_jobs)
        )
        self._task: Optional[asyncio.Task[str]] = None
        self._query: Optional[QuerySession] = None
        self._session_id = ""
        self._closed = False
        self.last_close_errors: tuple[str, ...] = ()
        self.task_runtime = task_runtime
        self._directive_sequence = 0
        self._control_tasks: set[asyncio.Task[object]] = set()
        self._environment_leases: dict[str, EnvironmentLease] = {}
        self._suspended_environments: dict[str, EnvironmentLease] = {}
        self._environment_suspend_lock = asyncio.Lock()
        self._hitl_failure_counts: dict[str, int] = {}
        self.resource_registry = (
            resource_registry or InlineRuntimeResourceRegistry())
        self.query_engine = QueryEngine(
            self._turn,
            task_runtime=task_runtime,
            require_application_request=strict_application_request,
            runtime_identity=runtime_identity,
            harness_release=harness_release,
            retry_policy=retry_policy,
            sandbox_binding=sandbox_binding,
            continuation=continuation,
            recover_validator=self._validate_task_session_start,
        )
        self.runtime_identity = runtime_identity or RuntimeIdentity()
        self.environment_runtime = environment_runtime
        self.environment_lifecycle = environment_lifecycle
        self.environment_pool = environment_pool
        self.environment_reaper = environment_reaper
        self.workspace_store = workspace_store
        self.affinity_store = affinity_store
        self.workspace_retention_reaper = workspace_retention_reaper
        self.workspace_mount_port = workspace_mount_port
        self.wait_store = wait_store
        if self.task_runtime is not None and wait_store is not None:
            setattr(self.task_runtime, "wait_store", wait_store)
        if self.task_runtime is not None:
            setattr(
                self.task_runtime,
                "fence_acquired_callback",
                cast(
                    Callable[[object], None],
                    self._bind_workspace_fence_after_task_acquire,
                ),
            )
            setattr(
                self.task_runtime,
                "fence_heartbeat_callback",
                cast(
                    Callable[[object], None],
                    self._bind_workspace_fence_after_task_acquire,
                ),
            )
        self.wait_policy = wait_policy or WaitExecutionPolicy()
        self.wake_inbox = wake_inbox
        self.wait_resume_verifier: Optional[WaitResumeVerifier] = None
        self.wait_executor: Optional[WaitRecordExecutor] = None
        self.wait_executor_interval_seconds = max(
            0.1, float(wait_executor_interval_seconds))
        self.data_plane_port = data_plane_port
        self.suspend_checker = suspend_checker
        self.last_suspend_decision = None
        self.sandbox_binding = sandbox_binding
        self.approval_resolver = approval_resolver
        self.approval_case_store = approval_case_store
        self.approval_consumption_store = approval_consumption_store
        if self.task_runtime is not None:
            setattr(
                self.task_runtime,
                "approval_case_store",
                approval_case_store,
            )
        self.task_session_bindings = task_session_bindings
        self.business_documents = business_documents
        self.max_model_phase_restarts = max(
            1, int(max_model_phase_restarts))
        set_evidence_store = getattr(
            self._turn, "set_evidence_lifecycle_store", None)
        if callable(set_evidence_store):
            set_evidence_store(evidence_lifecycle_store)
        self.release_control = release_control
        self.release_control_store = release_control_store
        self.user_input_resolver = user_input_resolver
        self.control_ports: RuntimeControlPorts = (
            build_runtime_control_ports(self))
        self._turn.set_acceptance_evaluator(acceptance_evaluator)
        self._turn.set_verification_ports(verification_ports)
        self._turn.set_control_plane(control_plane)
        self._turn.set_runtime_snapshot_provider(self._runtime_snapshot)
        set_routing_sink = getattr(
            self._turn, "set_routing_state_sink", None)
        if callable(set_routing_sink):
            set_routing_sink(self._persist_routing_state)
        set_model_phase_recorder = getattr(
            self._turn, "set_model_phase_recorder", None)
        if callable(set_model_phase_recorder):
            set_model_phase_recorder(self._record_model_phase)
        set_durable_operation_recorder = getattr(
            self._turn, "set_durable_operation_recorder", None)
        if callable(set_durable_operation_recorder):
            set_durable_operation_recorder(
                self._record_durable_tool_operation)
        set_tool_result_recorder = getattr(
            self._turn, "set_tool_invocation_result_recorder", None)
        if callable(set_tool_result_recorder):
            set_tool_result_recorder(
                self._record_tool_invocation_result)
        set_tool_dispatch_loader = getattr(
            self._turn, "set_pending_tool_dispatch_loader", None)
        if callable(set_tool_dispatch_loader):
            set_tool_dispatch_loader(self._load_pending_tool_dispatch)
        self.resource_registry.register(AsyncCloseResource(
            "harness",
            self._turn.close_runtime_resources,
        ))
        if self.subagents is not None:
            self.resource_registry.register(AsyncCloseResource(
                "subagents",
                self.subagents.shutdown,
            ))
        if self.shell_jobs is not None:
            self.resource_registry.register(AsyncCloseResource(
                "shell_jobs",
                self.shell_jobs.shutdown,
            ))
        if self.mcp_supervisor is not None:
            self.resource_registry.register(AsyncCloseResource(
                "mcp",
                self.mcp_supervisor.close_all,
            ))
        self._unsubscribe_checkpoints = self.bus.subscribe(
            self._record_checkpoint_event)
        self._unsubscribe_side_effects = self.bus.subscribe(
            self._record_side_effect_event)
        self._unsubscribe_directives = self.bus.subscribe(
            self._record_directive_event)
        self._unsubscribe_routing = self.bus.subscribe(
            self._record_routing_state_event)

    @property
    def loop(self) -> AgentLoop:
        """Legacy AgentLoop view retained for session command adapters."""
        loop = getattr(self._turn, "loop", None)
        if not isinstance(loop, AgentLoop):
            raise RuntimeError("当前 Harness 端口不暴露 AgentLoop 兼容视图")
        return loop

    @property
    def turn_host(self) -> HarnessTurnControlPort:
        return self._turn

    def _runtime_snapshot(self, base: RuntimeSnapshot) -> RuntimeSnapshot:
        """每轮开始时刷新 MCP 健康状态，其余配置保持不可变快照。"""
        alive: frozenset[str] = frozenset()
        health_known = self.mcp_supervisor is not None
        if self.mcp_supervisor is not None:
            alive = frozenset(
                str(item["name"]) for item in self.mcp_supervisor.status()
                if item.get("alive"))
        snapshot = replace(
            base,
            alive_mcp_servers=alive,
            mcp_health_known=health_known,
        )
        task_id = str(
            getattr(self._query, "task_id", "")
            or getattr(self._turn, "current_task_id", "")
            or ""
        )
        if not task_id:
            return snapshot
        task_runtime = self.task_runtime
        if task_runtime is None:
            return snapshot
        try:
            state = task_runtime.inspect(task_id)
        except (KeyError, RuntimeError):
            return snapshot
        validator = getattr(
            task_runtime, "validate_execution_fence", None)
        return replace(
            snapshot,
            workspace_id=state.workspace_id,
            execution_epoch=state.execution_epoch,
            fence_token=state.fence_token,
            capability_grant=state.capability_grant,
            execution_fence_validator=(
                cast(Callable[[str, int, str, str], bool], validator)
                if callable(validator) else None
            ),
        )

    @property
    def bus(self) -> EventBus:
        return self._turn.bus

    @property
    def workspace_root(self) -> Path:
        return self._turn.workspace_root

    @property
    def tool_names(self) -> list[str]:
        return list(self._turn.tool_names)

    @property
    def current_action_id(self) -> str:
        return self._turn.current_action_id

    @property
    def active_task(self) -> Optional[asyncio.Task[str]]:
        return self._task

    def task_ready_timeline(
        self,
        task_id: str,
    ) -> TaskReadyTimeline | None:
        if self.task_runtime is None:
            return None
        getter = getattr(self.task_runtime, "task_ready_timeline", None)
        return getter(task_id) if callable(getter) else None

    def capacity_snapshot(self) -> CapacitySnapshot:
        environment: dict[str, object] = {}
        counts = getattr(self.environment_pool, "capacity_counts", None)
        if callable(counts):
            raw = counts()
            if isinstance(raw, Mapping):
                environment = dict(raw)
        environment["suspended"] = len(self._suspended_environments)
        ready = _int_value(environment.get("ready"), 0)
        per_template = environment.get("per_template_ready")
        env_metrics = {
            "warm_hit_rate": float(
                _float_value(environment.get("warm_hit_rate"), 0.0)),
            "environment_ready_ratio": _float_value(
                environment.get("environment_ready_ratio"), 0.0),
            "capacity_saturation_ratio": _float_value(
                environment.get("capacity_saturation_ratio"), 0.0),
            "environment_warm": float(
                _int_value(environment.get("warm"), 0)),
            "environment_idle": float(
                _int_value(environment.get("idle"), 0)),
            "environment_leased": float(
                _int_value(environment.get("leased"), 0)),
            "environment_creating": float(
                _int_value(environment.get("creating"), 0)),
            "environment_suspended": float(
                _int_value(environment.get("suspended"), 0)),
        }
        controller = getattr(self.task_runtime, "capacity", None)
        limits = getattr(controller, "limits", None)
        extra = [
            CapacityResourceSnapshot(
                name="subagents",
                active=_active_count(self.subagents),
                limit=int(getattr(limits, "max_subagents", 0) or 0),
                saturation=_ratio(
                    _active_count(self.subagents),
                    int(getattr(limits, "max_subagents", 0) or 0),
                ),
            ),
            CapacityResourceSnapshot(
                name="mcp",
                active=sum(
                    1 for item in self.mcp_supervisor.status()
                    if item.get("alive")
                ) if self.mcp_supervisor is not None else 0,
                limit=int(
                    getattr(limits, "max_mcp_connections", 0) or 0),
                saturation=_ratio(
                    sum(
                        1 for item in self.mcp_supervisor.status()
                        if item.get("alive")
                    ) if self.mcp_supervisor is not None else 0,
                    int(getattr(limits, "max_mcp_connections", 0) or 0),
                ),
            ),
            CapacityResourceSnapshot(
                name="shell_jobs",
                active=_active_count(self.shell_jobs),
                limit=int(getattr(limits, "max_shell_jobs", 0) or 0),
                saturation=_ratio(
                    _active_count(self.shell_jobs),
                    int(getattr(limits, "max_shell_jobs", 0) or 0),
                ),
            ),
            CapacityResourceSnapshot(
                name="browser_sessions",
                active=0,
                limit=int(
                    getattr(limits, "max_browser_sessions", 0) or 0),
                saturation=0.0,
            ),
            CapacityResourceSnapshot(
                name="storage",
                limit=1,
                saturation=float(
                    getattr(limits, "storage_pressure", 0.0) or 0.0),
            ),
            CapacityResourceSnapshot(
                name="control_plane",
                limit=1,
                saturation=float(
                    getattr(
                        limits, "control_plane_pressure", 0.0) or 0.0),
            ),
        ]
        builder = getattr(
            self.task_runtime, "capacity_snapshot", None)
        if not callable(builder):
            return CapacitySnapshot(
                snapshot_id="",
                resources=tuple(extra),
                metrics=env_metrics,
                per_template_ready=(
                    {
                        str(key): int(value)
                        for key, value in per_template.items()
                    }
                    if isinstance(per_template, Mapping) else {}
                ),
            )
        return cast(CapacitySnapshot, builder(
            environment_ready=ready,
            per_template_ready=(
                {
                    str(key): int(value)
                    for key, value in per_template.items()
                }
                if isinstance(per_template, Mapping) else {}
            ),
            extra_resources=tuple(extra),
            env_metrics=env_metrics,
        ))

    def begin_drain(self) -> None:
        begin = getattr(self.task_runtime, "begin_drain", None)
        if callable(begin):
            begin()

    async def drain(self, timeout_seconds: float = 30.0) -> tuple[str, ...]:
        drain = getattr(self.task_runtime, "drain", None)
        interrupted = (
            tuple(await drain(timeout_seconds))
            if callable(drain) else ()
        )
        close = getattr(self.environment_pool, "close", None)
        if callable(close):
            await close()
        clear_all = getattr(
            self.affinity_store, "clear_all_active", None)
        if callable(clear_all):
            clear_all()
        else:
            clear_active = getattr(
                self.affinity_store, "clear_active", None)
            if callable(clear_active) and self._session_id:
                clear_active(self._session_id)
        return interrupted

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def run_once(
        self,
        message: str,
        *,
        images: Optional[list[ImageRef]] = None,
        tool_allowlist: Optional[list[str]] = None,
        reminder_ids: Optional[list[str]] = None,
        application_request: Optional[ApplicationRequest] = None,
        agent_contract: Optional[AgentContract] = None,
        task_id: str = "",
        runtime_execution_id: str = "",
        parent_task_id: str = "",
        idempotency_key: str = "",
        call_id: str = "",
        continuation: Optional[TaskContinuation] = None,
        cancel_mode: TaskCancelMode | str = TaskCancelMode.COOPERATIVE,
        environment: Optional[EnvironmentInstance] = None,
    ) -> str:
        """执行一次完整 turn；供 headless/API 复用。"""
        query = self.start_query(
            message,
            images=images,
            tool_allowlist=tool_allowlist,
            reminder_ids=reminder_ids,
            application_request=application_request,
            agent_contract=agent_contract,
            task_id=task_id,
            runtime_execution_id=runtime_execution_id,
            parent_task_id=parent_task_id,
            idempotency_key=idempotency_key,
            call_id=call_id,
            continuation=continuation,
            cancel_mode=cancel_mode,
            environment=environment,
        )
        async for _ in query.events:
            pass
        return await query.wait()

    def bind_session(self, session_id: Optional[str]) -> None:
        """绑定持久会话 id；每轮由 AgentLoop 生成新的 turn snapshot。"""
        self._session_id = session_id or ""
        self._turn.bind_session(session_id)

    def configure_wait_control(
        self,
        *,
        wait_store: WaitRecordStorePort,
        wake_inbox: WakeInboxPort,
        policy: WaitExecutionPolicy | None = None,
        resume_probes: Mapping[str, ResumeProbe] | None = None,
        required_resume_probes: Sequence[str] = (),
    ) -> WaitRecordExecutor:
        self.wait_store = wait_store
        self.wake_inbox = wake_inbox
        self.wait_policy = policy or self.wait_policy
        self.wait_resume_verifier = WaitResumeVerifier(
            probes=resume_probes or {},
            required_probes=required_resume_probes,
        )
        self.wait_executor = WaitRecordExecutor(
            wait_store,
            wake_inbox,
            cast(WaitExecutionHandlerPort, self),
            policy=self.wait_policy,
            interval_seconds=self.wait_executor_interval_seconds,
        )
        self.resource_registry.register(AsyncCloseResource(
            "wait_executor", self.wait_executor.stop))
        return self.wait_executor

    async def submit_wait_wake(
        self,
        *,
        task_id: str,
        source: str = "external_message",
        wait_id: str = "",
        resume_token: str = "",
        event_type: str = "",
        payload: Mapping[str, object] | None = None,
    ) -> WakeEvent:
        if self.wake_inbox is None:
            raise RuntimeError("Wake Inbox 未配置")
        return self.wake_inbox.enqueue(WakeEvent(
            event_id="",
            task_id=task_id,
            session_id=self._session_id,
            source=source,
            wait_id=wait_id,
            resume_token=resume_token,
            event_type=event_type,
            payload=payload or {},
        ))

    async def submit_approval_wake(
        self,
        payload: ApprovalWakePayload,
    ) -> WakeEvent:
        if self.wake_inbox is None:
            raise RuntimeError("Wake Inbox 未配置")
        get_case = getattr(self.approval_case_store, "get", None)
        case = get_case(payload.approval_case_id) if callable(get_case) else None
        get_wait = getattr(self.wait_store, "get", None)
        wait = get_wait(payload.wait_id) if callable(get_wait) else None
        if case is None or wait is None:
            raise ValueError("approval wake references unknown case or wait")
        errors = payload.validate(case=case, wait=wait)
        if errors:
            raise ValueError("; ".join(errors))
        return self.wake_inbox.enqueue(WakeEvent(
            event_id=payload.event_id,
            task_id=payload.task_id,
            session_id=wait.session_id,
            source="business_event",
            wait_id=payload.wait_id,
            resume_token=wait.resume_token,
            event_type="approval",
            payload=payload.to_mapping(),
        ))

    async def resume_wait(self, record: WaitRecord) -> bool:
        if (
            self._query is None
            or self._query.task_id != record.task_id
        ):
            return False
        return await self._wake_loop_waiter(
            record.resume_token or record.wait_id)

    async def poll_wait(self, record: WaitRecord) -> bool:
        """Refresh one external operation and wake a detached Task."""
        raw_ref = record.metadata.get("external_ref")
        if (
            self.task_runtime is None
            or self.wait_store is None
            or not isinstance(raw_ref, Mapping)
        ):
            return False
        try:
            ref = ExternalObjectRef.from_mapping(raw_ref)
            query = getattr(self.task_runtime, "authoritative_query", None)
            if query is None:
                return False
            observation = await query.query(ref)
        except Exception:
            return False
        now = time.time()
        if observation.state.terminal:
            if self._query is not None and (
                self._query.task_id == record.task_id
            ):
                self.wait_store.update(replace(
                    record,
                    metadata={
                        **dict(record.metadata),
                        "next_poll_at": now + 1.0,
                        "last_observation": observation.to_dict(),
                    },
                ))
                return False
            wake = WakeEvent(
                event_id="",
                task_id=record.task_id,
                source="business_event",
                wait_id=record.wait_id,
                resume_token=record.resume_token,
                session_id=record.session_id,
                event_type="external_operation",
                payload=observation.to_dict(),
            )
            self._validate_task_session_start(
                task_id=record.task_id,
                session_id=record.session_id,
                runtime_execution_id="",
            )
            resume_runtime_wait = getattr(
                self.task_runtime, "resume_waiting_task", None)
            if not callable(resume_runtime_wait):
                return False
            return bool(await resume_runtime_wait(
                record.task_id,
                wake,
                LoopTurnExecutor(
                    self._turn,
                    self.query_engine.continuation,
                    session_id=record.session_id,
                    expected_release=self.query_engine.harness_release,
                ),
            ))
        next_poll = (
            observation.poll_after
            if observation.poll_after > now
            else now + 1.0
        )
        self.wait_store.update(replace(
            record,
            metadata={
                **dict(record.metadata),
                "next_poll_at": min(
                    next_poll,
                    observation.deadline_at
                    if observation.deadline_at is not None
                    else next_poll,
                ),
                "last_observation": observation.to_dict(),
            },
        ))
        return False

    async def escalate_wait(self, record: WaitRecord) -> bool:
        await self.bus.emit(TaskStateChanged(
            task_id=record.task_id,
            state="waiting",
            previous_state="waiting",
            reason="wait deadline escalated",
            resume_token=record.resume_token,
        ))
        return True

    async def fail_wait(self, record: WaitRecord) -> bool:
        if record.approval_case_id and self.approval_case_store is not None:
            expire = getattr(self.approval_case_store, "expire", None)
            if callable(expire):
                try:
                    expire(record.approval_case_id)
                except KeyError:
                    pass
        if self.task_runtime is None:
            return False
        return await self.task_runtime.cancel(record.task_id)

    async def deliver_wake(
        self,
        event: WakeEvent,
        record: WaitRecord,
    ) -> bool:
        if self._query is None or self._query.task_id != record.task_id:
            resume_runtime_wait = getattr(
                self.task_runtime, "resume_waiting_task", None)
            if callable(resume_runtime_wait):
                resumed = bool(await resume_runtime_wait(
                    record.task_id,
                    event,
                ))
                if not resumed:
                    self._record_hitl_failure(
                        "approval_resume"
                        if event.event_type == "approval"
                        else "resume")
                return resumed
            return False
        payload = dict(event.payload)
        if event.event_type == "approval":
            resolved = self.resolve_task_approval(
                record.task_id,
                str(payload.get("request_id") or record.resume_token),
                str(payload.get("decision") or "approve"),
            )
            if not resolved:
                self._record_approval_resume_failure(record)
            return resolved
        if event.event_type == "user_input":
            return self.resolve_task_user_input(
                record.task_id,
                str(payload.get("request_id") or record.resume_token),
                str(payload.get("content") or ""),
                action=str(payload.get("action") or "submit"),
            )
        return await self._wake_loop_waiter(
            record.resume_token or record.wait_id)

    async def _wake_loop_waiter(self, request_id: str) -> bool:
        resume = getattr(self._turn, "_resume_waiting", None)
        if not callable(resume):
            return False
        await resume(request_id)
        return True

    def _record_approval_resume_failure(
        self,
        record: WaitRecord,
    ) -> None:
        self._record_hitl_failure("approval_resume")
        case_id = str(record.approval_case_id or "")
        if not case_id or self.approval_case_store is None:
            return
        record_failure = getattr(
            self.approval_case_store, "record_resume_failure", None)
        if callable(record_failure):
            record_failure(case_id)

    def approval_metrics(self, *, now: float | None = None) -> object | None:
        metrics = getattr(self.approval_case_store, "metrics", None)
        return metrics(now=now) if callable(metrics) else None

    def hitl_metrics(
        self,
        *,
        workflow_total_seconds: float | None = None,
        now: float | None = None,
    ) -> HITLMetricsSnapshot:
        list_waits = getattr(self.wait_store, "list_all", None)
        wait_records = (
            tuple(list_waits()) if callable(list_waits) else ())
        list_cases = getattr(self.approval_case_store, "list_all", None)
        approval_cases = (
            tuple(list_cases()) if callable(list_cases) else ())
        shell_jobs = _active_count(self.shell_jobs)
        subagents = _active_count(self.subagents)
        connections = (
            sum(
                1 for item in self.mcp_supervisor.status()
                if item.get("alive")
            )
            if self.mcp_supervisor is not None else 0
        )
        return build_hitl_metrics(
            wait_records=wait_records,
            approval_cases=approval_cases,
            failure_counts=self._hitl_failure_counts,
            live_processes=shell_jobs,
            live_environments=(
                len(self._environment_leases)
                + len(self._suspended_environments)
            ),
            live_connections=connections,
            live_background_tasks=shell_jobs + subagents,
            workflow_total_seconds=workflow_total_seconds,
            now=now,
        )

    def _record_hitl_failure(self, kind: str) -> None:
        key = str(kind or "").strip()
        if not key:
            return
        self._hitl_failure_counts[key] = (
            self._hitl_failure_counts.get(key, 0) + 1)

    def set_continuation(
        self,
        continuation: Optional[RuntimeContinuationPort],
    ) -> None:
        self.query_engine.continuation = continuation

    def bind_task_session(
        self,
        binding: TaskSessionBinding,
    ) -> TaskSessionBinding:
        if self.task_session_bindings is None:
            raise RuntimeError("TaskSessionBinding store 未配置")
        return self.task_session_bindings.bind(binding)

    def task_session_binding(
        self,
        task_id: str,
    ) -> TaskSessionBinding | None:
        if self.task_session_bindings is None:
            return None
        return self.task_session_bindings.for_task(task_id)

    def revoke_task_session(
        self,
        binding_id: str,
        *,
        actor_id: str,
        reason: str,
    ) -> TaskSessionBinding:
        if self.task_session_bindings is None:
            raise RuntimeError("TaskSessionBinding store 未配置")
        return self.task_session_bindings.revoke(
            binding_id,
            actor_id=actor_id,
            reason=reason,
        )

    def register_business_document_schema(
        self,
        schema: BusinessDocumentSchema,
    ) -> None:
        if self.business_documents is None:
            raise RuntimeError("BusinessDocument store 未配置")
        register = getattr(self.business_documents, "register_schema", None)
        if not callable(register):
            raise RuntimeError("BusinessDocument schema registry unavailable")
        register(schema)

    def register_business_document_migration(
        self,
        migration: BusinessDocumentMigration,
    ) -> None:
        if self.business_documents is None:
            raise RuntimeError("BusinessDocument store 未配置")
        register = getattr(
            self.business_documents, "register_migration", None)
        if not callable(register):
            raise RuntimeError(
                "BusinessDocument migration registry unavailable")
        register(migration)

    def create_business_document(
        self,
        document: BusinessDocument,
    ) -> BusinessDocument:
        if self.business_documents is None:
            raise RuntimeError("BusinessDocument store 未配置")
        create = getattr(self.business_documents, "create", None)
        if not callable(create):
            raise RuntimeError("BusinessDocument create unavailable")
        return cast(BusinessDocument, create(document))

    def commit_business_document(
        self,
        patch: BusinessDocumentPatch,
    ) -> BusinessDocument:
        if self.business_documents is None:
            raise RuntimeError("BusinessDocument store 未配置")
        return self.business_documents.commit(patch)

    def business_document(
        self,
        document_id: str,
    ) -> BusinessDocument | None:
        if self.business_documents is None:
            return None
        return self.business_documents.get(document_id)

    def record_task_phase(
        self,
        task_id: str,
        phase: TaskPhaseDescriptor | Mapping[str, object],
        *,
        event_id: str = "",
        event_type: str = "task_phase",
        payload: Mapping[str, object] | None = None,
        publish_notification: bool = True,
    ) -> RuntimeTaskState:
        if self.task_runtime is None:
            raise RuntimeError("Runtime 未配置 task runtime")
        return self.task_runtime.record_task_phase(
            task_id,
            phase,
            event_id=event_id,
            event_type=event_type,
            payload=payload,
            publish_notification=publish_notification,
        )

    def task_phase(self, task_id: str) -> TaskPhaseDescriptor | None:
        if self.task_runtime is None:
            return None
        return self.task_runtime.inspect(task_id).phase

    def commit_session_changes(
        self,
        request: SessionCommitRequest,
        *,
        invalidate: Callable[[str], object] | None = None,
    ) -> CrossStoreCommitResult:
        """Commit a document patch and ordered Task events as one Session change."""
        return self._session_commit_service(
            invalidate=invalidate,
        ).commit(request)

    def recover_pending_commits(
        self,
        *,
        invalidate: Callable[[str], object] | None = None,
    ) -> tuple[str, ...]:
        service = self._session_commit_service(invalidate=invalidate)
        results = service.recover_pending()
        return tuple(
            str(result.metadata.get("transaction_id") or "")
            for result in results
            if result.metadata.get("transaction_id")
        )

    def _session_commit_service(
        self,
        *,
        invalidate: Callable[[str], object] | None,
    ) -> SessionCommitService:
        if self.business_documents is None:
            raise RuntimeError("BusinessDocument store 未配置")
        if self.task_runtime is None:
            raise RuntimeError("Runtime 未配置 task runtime")
        coordinator = getattr(
            self.task_runtime, "commit_coordinator", None)
        if not isinstance(
            coordinator, DurableCrossStoreCommitCoordinator):
            raise RuntimeError("Durable commit coordinator 未配置")
        envelope_store = getattr(
            self.task_runtime, "session_commit_store", None)
        if envelope_store is None:
            raise RuntimeError("Session Commit Envelope store 未配置")
        return SessionCommitService(
            coordinator,
            self.business_documents,
            cast(SessionTaskRuntimePort, self.task_runtime),
            cast(SessionCommitEnvelopeStorePort, envelope_store),
            invalidate=invalidate,
        )

    def register_side_effect_query(
        self,
        system: str,
        resolver: object,
    ) -> None:
        """Register an authoritative query adapter for external effects."""
        if self.task_runtime is None:
            raise RuntimeError("Runtime 未配置 task runtime")
        registry = getattr(
            self.task_runtime, "authoritative_query", None)
        register = getattr(registry, "register", None)
        if not callable(register):
            raise RuntimeError("Authoritative side-effect query unavailable")
        register(system, resolver)

    async def _record_durable_tool_operation(
        self,
        tool_call: object,
        operation: DurableToolOperation,
    ) -> None:
        if self.task_runtime is None or self._query is None:
            return
        task_id = self._query.task_id
        state = self.task_runtime.inspect(task_id)
        call_id = str(getattr(tool_call, "id", "") or "")
        effect = next((
            item for item in state.side_effects
            if str(item.metadata.get("tool_call_id") or "") == call_id
        ), None)
        reference = operation.external_ref
        if effect is not None:
            certainty = (
                SideEffectSubmissionCertainty.CONFIRMED
                if operation.resolved_status.accepted
                else SideEffectSubmissionCertainty.UNKNOWN
            )
            self.task_runtime.update_side_effect(
                task_id,
                effect.effect_id,
                SideEffectStatus.PENDING,
                external_object_id=(
                    reference.object_id if reference is not None else ""),
                external_object_type=(
                    reference.object_type if reference is not None else ""),
                external_system=(
                    reference.system if reference is not None else ""),
                submission_certainty=certainty,
                authoritative_query=(
                    {
                        "operation": reference.query_operation,
                        "arguments": dict(reference.query_arguments),
                    }
                    if reference is not None else None
                ),
                evidence={
                    "durable_operation": operation.to_dict(),
                },
                preflight={
                    "status": operation.resolved_status.value,
                    "durable_operation_id": operation.operation_id,
                    "poll_after": operation.poll_after,
                },
            )
        self.task_runtime.record_event(
            task_id,
            {
                "tool_call_id": call_id,
                "operation": operation.to_dict(),
            },
            event_type="durable_tool_operation",
        )

    async def _record_routing_state_event(self, event: AgentEvent) -> None:
        if self.task_runtime is None or self._query is None:
            return
        if isinstance(event, RunStarted):
            state = self.task_runtime.inspect(self._query.task_id)
            routing = state.routing_state
            if (
                routing.turn_model_pin is None
                and routing.cache_epoch in {"", "0"}
                and not routing.cache_epoch_reason
            ):
                return
            restore = getattr(
                self._turn, "restore_model_routing_state", None)
            if callable(restore):
                restore(routing)
            return

    async def _persist_routing_state(
        self,
        routing_state: RoutingTaskState,
    ) -> None:
        if self.task_runtime is None or self._query is None:
            return
        self.task_runtime.record_routing_state(
            self._query.task_id,
            routing_state,
        )

    async def _record_model_phase(
        self,
        record: ModelPhaseRecord,
    ) -> None:
        if self.task_runtime is None or self._query is None:
            return
        attempts = self._model_phase_attempts(
            self._query.task_id, record.request_id)
        if record.phase is ModelPhaseStatus.REQUEST_PREPARED:
            attempts += 1
            if attempts > self.max_model_phase_restarts:
                raise ModelAttemptLimitExceeded(
                    self._query.task_id,
                    record.request_id,
                    attempts,
                )
        record = replace(record, attempt=max(1, attempts))
        if (
            record.phase is ModelPhaseStatus.RESPONSE_COMMITTED
            and record.tool_invocations
        ):
            state = self.task_runtime.inspect(self._query.task_id)
            descriptor = state.phase or TaskPhaseDescriptor(
                kind="agent-loop",
                version=1,
                phase="model",
                status=TaskPhaseStatus.RUNNING,
                session_id=self._session_id,
            )
            checkpoint = {
                **dict(descriptor.checkpoint),
                "model_tool_dispatch": ModelToolDispatch(
                    step=record.step,
                    request_id=record.request_id,
                    response=record.response,
                    finish_reason=record.finish_reason,
                    invocations=record.tool_invocations,
                ).to_dict(),
            }
            self.task_runtime.record_task_phase(
                self._query.task_id,
                descriptor.advance(
                    phase=descriptor.phase,
                    status=TaskPhaseStatus.WAITING,
                    checkpoint=checkpoint,
                ).with_join(
                    dependency_task_ids=tuple(
                        item.invocation_id
                        for item in record.tool_invocations
                    ),
                    join_policy="all_terminal",
                ),
                event_id=record.record_id,
                event_type="model_phase",
                payload=record.to_dict(),
            )
            return
        self.task_runtime.record_event(
            self._query.task_id,
            record.to_dict(),
            event_type="model_phase",
        )

    def _model_phase_attempts(
        self,
        task_id: str,
        request_id: str,
    ) -> int:
        if self.task_runtime is None:
            return 0
        matching = 0
        for event in self.task_runtime.read_events(
                task_id,
                after_sequence=0,
                limit=100_000,
        ):
            payload = event.get("payload")
            if not (
                event.get("event_type") == "model_phase"
                and isinstance(payload, Mapping)
                and str(payload.get("phase") or "")
                == ModelPhaseStatus.REQUEST_PREPARED.value
                and str(payload.get("request_id") or "") == request_id
            ):
                continue
            matching += 1
        return matching

    async def _record_tool_invocation_result(
        self,
        tool_call: object,
        result: ToolExecutionResult,
    ) -> None:
        if self.task_runtime is None or self._query is None:
            return
        tool_call_id = str(getattr(tool_call, "id", "") or "")
        phase = self.task_runtime.inspect(self._query.task_id).phase
        if phase is None:
            return
        raw_dispatch = phase.checkpoint.get("model_tool_dispatch")
        if not isinstance(raw_dispatch, Mapping):
            return
        dispatch = ModelToolDispatch.from_dict(raw_dispatch)
        invocations = list(dispatch.invocations)
        target = next((
            item for item in invocations
            if item.tool_call_id == tool_call_id
        ), None)
        if target is None:
            return
        completed = target.complete(result)
        resolved = tuple(
            completed if item.tool_call_id == tool_call_id else item
            for item in invocations
        )
        all_terminal = all(
            ToolInvocationStatus(item.status).terminal
            for item in resolved
        )
        checkpoint = {
            **dict(phase.checkpoint),
            "model_tool_dispatch": ModelToolDispatch(
                step=dispatch.step,
                request_id=dispatch.request_id,
                response=dispatch.response,
                finish_reason=dispatch.finish_reason,
                invocations=resolved,
            ).to_dict(),
        }
        advanced = phase.advance(
            phase=phase.phase,
            status=(
                TaskPhaseStatus.RUNNING
                if all_terminal else TaskPhaseStatus.WAITING
            ),
            checkpoint=checkpoint,
        )
        if all_terminal:
            advanced = advanced.with_join(
                dependency_task_ids=(), join_policy="")
        self.task_runtime.record_task_phase(
            self._query.task_id,
            advanced,
            event_id=(
                f"{self._query.task_id}:tool:{tool_call_id}:result"),
            event_type="tool_invocation_result",
            payload={
                "invocation": completed.to_dict(),
                "all_terminal": all_terminal,
            },
        )

    async def _load_pending_tool_dispatch(
        self,
        step: int,
    ) -> ModelToolDispatch | None:
        if self.task_runtime is None or self._query is None:
            return None
        phase = self.task_runtime.inspect(self._query.task_id).phase
        if phase is None:
            return None
        raw = phase.checkpoint.get("model_tool_dispatch")
        if not isinstance(raw, Mapping):
            return None
        dispatch = ModelToolDispatch.from_dict(raw)
        return dispatch if dispatch.step == step else None

    async def _record_checkpoint_event(self, event: AgentEvent) -> None:
        """Project Harness checkpoint events into physical task state."""
        if self.task_runtime is None or self._query is None:
            return
        if isinstance(event, LoopPhaseChanged):
            if event.phase == "waiting":
                raw_wait = event.transition.get("waiting")
                wait = raw_wait if isinstance(raw_wait, Mapping) else {}
                self.task_runtime.record_waiting(
                    self._query.task_id,
                    WaitCondition(
                        kind=str(wait.get("kind") or WaitKind.EXTERNAL_EVENT.value),
                        request_id=str(wait.get("request_id") or ""),
                        reason=str(wait.get("reason") or event.reason),
                        resume_token=str(wait.get("resume_token") or ""),
                        deadline_at=(
                            float(wait["deadline_at"])
                            if wait.get("deadline_at") is not None else None
                        ),
                    ),
                )
                continuation = None
                capture = getattr(
                    self.query_engine.continuation, "capture_current", None)
                if callable(capture):
                    try:
                        continuation = capture(task_id=self._query.task_id)
                        self.task_runtime.record_continuation(
                            self._query.task_id,
                            continuation,
                        )
                    except (KeyError, RuntimeError):
                        pass
                suspend_result = await self._suspend_environment_for_waiting(
                    self._query.task_id,
                    wait,
                )
                if (
                    suspend_result.decision.allowed_to_suspend
                    and not suspend_result.suspended
                ):
                    self._record_hitl_failure("suspend")
                if callable(capture):
                    try:
                        continuation = capture(
                            task_id=self._query.task_id)
                        self.task_runtime.record_continuation(
                            self._query.task_id,
                            continuation,
                        )
                    except (KeyError, RuntimeError):
                        pass
                wait_record = record_wait_record(
                    self.wait_store,
                    task_id=self._query.task_id,
                    session_id=self._session_id,
                    wait=wait,
                    continuation=continuation,
                    decision=suspend_result.decision,
                    suspend_result=suspend_result,
                )
                if (
                    wait_record is not None
                    and wait_record.approval_case_id
                    and self.approval_case_store is not None
                ):
                    bind_wait = getattr(
                        self.approval_case_store, "bind_wait", None)
                    if callable(bind_wait):
                        try:
                            bind_wait(
                                wait_record.approval_case_id,
                                wait_record.wait_id,
                            )
                        except KeyError:
                            pass
                request_checkpoint = getattr(
                    self.task_runtime, "request_checkpoint", None)
                if callable(request_checkpoint):
                    kind = str(wait.get("kind") or "external_event")
                    request_checkpoint(
                        self._query.task_id,
                        (
                            CheckpointTrigger.APPROVAL
                            if kind == "approval"
                            else CheckpointTrigger.WAITING
                        ),
                        reason=f"task entered {kind} wait",
                        metadata={
                            "wait_id": (
                                wait_record.wait_id
                                if wait_record is not None else ""),
                            "resume_token": str(
                                wait.get("resume_token")
                                or wait.get("request_id") or ""),
                        },
                    )
            elif event.previous_phase == "waiting":
                wait_pending: tuple[WaitRecord, ...] = ()
                find_pending = getattr(
                    self.wait_store, "find_pending", None)
                if callable(find_pending):
                    wait_pending = find_pending(
                        task_id=self._query.task_id)
                record = wait_pending[0] if wait_pending else None
                try:
                    await self._resume_environment_from_waiting(
                        self._query.task_id,
                        record,
                    )
                except Exception:
                    strategy = (
                        record.strategy if record is not None
                        else WaitExecutionStrategy.RUNNING
                    )
                    self._record_hitl_failure(
                        "restore"
                        if WaitExecutionStrategy(strategy) in {
                            WaitExecutionStrategy.DEEP_SUSPEND,
                            WaitExecutionStrategy.WORKSPACE_ONLY,
                        }
                        else "resume"
                    )
                    raise
                resolve_wait_record(self.wait_store, self._query.task_id)
                self.task_runtime.record_resumed(self._query.task_id)
            return
        if isinstance(event, ContextCheckpointCreated):
            task_state = self.task_runtime.inspect(self._query.task_id)
            pending = _pending_side_effect_ids(task_state)
            checkpoint = RuntimeCheckpointRef(
                checkpoint_id=event.checkpoint_id,
                kind="context",
                session_id=event.session_id or self._session_id,
                turn_id=event.turn_id or self._query.turn_id,
                task_id=self._query.task_id,
                digest=event.history_hash,
                safe_to_resume=not pending,
                state_snapshot_id=self.task_runtime.state_ref(
                    self._query.task_id).state_id,
                environment_digest=task_state.environment_digest,
                pending_side_effects=pending,
                created_at=time.time(),
                metadata={
                    "checkpoint_trigger": (
                        CheckpointTrigger.TURN_START.value
                        if event.phase == "start"
                        else CheckpointTrigger.TURN_END.value
                    ),
                    "checkpoint_phase": event.phase,
                },
            )
        elif isinstance(event, CompactCheckpointCreated):
            task_state = self.task_runtime.inspect(self._query.task_id)
            pending = _pending_side_effect_ids(task_state)
            checkpoint = RuntimeCheckpointRef(
                checkpoint_id=event.checkpoint_id,
                kind="compact",
                session_id=self._session_id,
                turn_id=self._query.turn_id,
                task_id=self._query.task_id,
                digest=event.summary_digest,
                safe_to_resume=not pending,
                state_snapshot_id=self.task_runtime.state_ref(
                    self._query.task_id).state_id,
                environment_digest=task_state.environment_digest,
                pending_side_effects=pending,
                created_at=time.time(),
                metadata={
                    "checkpoint_trigger": (
                        CheckpointTrigger.COMPACTION.value),
                    "compact_trigger": event.trigger,
                },
            )
        else:
            return
        self.task_runtime.record_checkpoint(
            self._query.task_id, checkpoint)
        capture = getattr(self.query_engine.continuation, "capture_current", None)
        if callable(capture):
            try:
                self.task_runtime.record_continuation(
                    self._query.task_id,
                    capture(
                        task_id=self._query.task_id,
                        checkpoint_id=checkpoint.checkpoint_id,
                    ),
                )
            except (KeyError, RuntimeError):
                pass

    async def _record_side_effect_event(self, event: AgentEvent) -> None:
        await record_side_effect_event(self, event, self.loop)

    def start_query(
        self,
        message: str,
        *,
        images: Optional[list[ImageRef]] = None,
        tool_allowlist: Optional[list[str]] = None,
        reminder_ids: Optional[list[str]] = None,
        application_request: Optional[ApplicationRequest] = None,
        agent_contract: Optional[AgentContract] = None,
        task_id: str = "",
        runtime_execution_id: str = "",
        parent_task_id: str = "",
        session_id: str = "",
        idempotency_key: str = "",
        call_id: str = "",
        continuation: Optional[TaskContinuation] = None,
        cancel_mode: TaskCancelMode | str = TaskCancelMode.COOPERATIVE,
        environment: Optional[EnvironmentInstance] = None,
    ) -> QuerySession:
        """启动一条可消费 QueryEvent 流；同一 Runtime 不允许并发两轮。"""
        if self.is_running:
            raise RuntimeError("已有任务正在运行")
        self._validate_task_session_start(
            task_id=task_id,
            session_id=session_id or self._session_id,
            runtime_execution_id=runtime_execution_id,
        )
        if self.subagents is not None and self.task_runtime is not None:
            request_checkpoint = getattr(
                self.task_runtime, "request_checkpoint", None)
            if callable(request_checkpoint):
                try:
                    setattr(
                        self.subagents,
                        "checkpoint_request",
                        request_checkpoint,
                    )
                except Exception:
                    pass
        self._query = self.query_engine.start(
            message,
            images=images,
            tool_allowlist=tool_allowlist,
            reminder_ids=reminder_ids,
            application_request=application_request,
            agent_contract=agent_contract,
            task_id=task_id,
            runtime_execution_id=runtime_execution_id,
            parent_task_id=parent_task_id,
            session_id=session_id or self._session_id,
            idempotency_key=idempotency_key,
            call_id=call_id,
            continuation=continuation,
            cancel_mode=cancel_mode,
            environment=environment,
        )
        self._task = self._query.task
        return self._query

    def _validate_task_session_start(
        self,
        *,
        task_id: str,
        session_id: str,
        runtime_execution_id: str,
    ) -> None:
        if (
            self.task_session_bindings is None
            or self.task_runtime is None
            or not task_id
        ):
            return
        try:
            state = self.task_runtime.inspect(task_id)
        except KeyError:
            return
        binding = self.task_session_bindings.for_task(task_id)
        if binding is None:
            get_task = getattr(self.task_runtime, "task", None)
            task = get_task(task_id) if callable(get_task) else None
            origin_session_id = str(
                getattr(task, "origin_session_id", "") or "")
            requested_session_id = str(session_id or "")
            if (
                not origin_session_id
                or not requested_session_id
                or requested_session_id == origin_session_id
            ):
                return
            raise RuntimeError(
                f"Task {task_id} 跨 Session 继续需要显式 "
                "TaskSessionBinding")
        identity = self.runtime_identity
        decision = self.task_session_bindings.verify(
            binding_id=binding.binding_id,
            task_id=task_id,
            session_id=session_id,
            tenant_id=identity.tenant_id,
            principal_id=identity.principal_id,
            checkpoint_id=(
                state.checkpoint.checkpoint_id
                if state.checkpoint is not None else ""),
            workspace_id=state.workspace_id,
            environment_id=state.environment_digest,
        )
        if not decision.allowed:
            raise RuntimeError(
                "TaskSessionBinding 校验失败: "
                + "; ".join(decision.reasons))

    def start_turn(
        self,
        message: str,
        *,
        images: Optional[list[ImageRef]] = None,
        application_request: Optional[ApplicationRequest] = None,
    ) -> asyncio.Task[str]:
        """兼容入口：启动后台 turn 并返回底层 task。"""
        return self.start_query(
            message,
            images=images,
            application_request=application_request,
        ).task

    steer = submit_task_directive

    def steer_task(
        self,
        task_id: str,
        message: str,
        *,
        images: Optional[list[ImageRef]] = None,
    ) -> str:
        if self._query is None or self._query.task_id != task_id:
            raise KeyError(f"Task 不是当前活动任务: {task_id}")
        return self.steer(message, images=images)

    def resolve_task_approval(
        self,
        task_id: str,
        request_id: str,
        decision: str,
    ) -> bool:
        if self.approval_resolver is None:
            return False
        if self._query is None or self._query.task_id != task_id:
            return False
        return bool(self.approval_resolver(task_id, request_id, decision))

    def resolve_task_user_input(
        self,
        task_id: str,
        request_id: str,
        content: str,
        *,
        action: str = "submit",
    ) -> bool:
        if self.user_input_resolver is None:
            return False
        if self._query is None or self._query.task_id != task_id:
            return False
        return bool(self.user_input_resolver(
            task_id, request_id, content, action))

    def drain_steering(self) -> list[SteeringInput | str]:
        """取走任务结束后未送达的 steering 项。"""
        return [
            item.text
            if isinstance(item, SteeringInput) and not item.images
            else item
            for item in self._turn.drain_steering()
        ]

    async def stop(self) -> bool:
        """取消当前 turn 并等待清理；无活动任务返回 False。"""
        task = self._task
        if task is None or task.done():
            self._task = None
            return False
        if self._query is not None:
            self._turn.abort_current_turn()
            await self._query.cancel()
        else:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._query = None
        self._task = None
        return True

    interrupt_current_action = interrupt_action

    async def interrupt_task_action(
        self,
        task_id: str,
        reason: str = "operator requested action interrupt",
    ) -> bool:
        if self._query is None or self._query.task_id != task_id:
            return False
        if self._query.done:
            return False
        await self.interrupt_current_action(reason, task_id=task_id)
        return True

    def _record_directive_event(self, event: AgentEvent) -> None:
        record_directive_event(self, event)

    async def reload_mcp(self) -> Sequence[str]:
        if self.mcp_reload is None:
            return []
        return await self.mcp_reload()

    async def close(self) -> None:
        """释放子代理与 MCP 后台资源；可重复调用。"""
        if self._closed:
            return
        self._closed = True
        control_tasks = tuple(self._control_tasks)
        self._control_tasks.clear()
        if control_tasks:
            _done, pending = await asyncio.wait(
                control_tasks,
                timeout=30.0,
            )
            for control_task in pending:
                control_task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            await asyncio.gather(*control_tasks, return_exceptions=True)
        await self.stop()
        self._unsubscribe_checkpoints()
        self._unsubscribe_side_effects()
        self._unsubscribe_directives()
        self._unsubscribe_routing()
        self.last_close_errors = await self.resource_registry.close_all()

    def inspect_task(self, task_id: Optional[str] = None) -> Optional[RuntimeTaskState]:
        """Return physical state without exposing the underlying asyncio task."""
        if self.task_runtime is None:
            return None
        resolved = task_id or (
            self._query.task_id if self._query is not None else "")
        if not resolved:
            return None
        return self.task_runtime.inspect(resolved)

    def task_state_ref(
        self,
        task_id: Optional[str] = None,
    ) -> Optional[RuntimeStateRef]:
        """Return an opaque immutable reference to the current task state."""
        if self.task_runtime is None:
            return None
        resolved = task_id or (
            self._query.task_id if self._query is not None else "")
        if not resolved:
            return None
        return self.task_runtime.state_ref(resolved)

    def checkpoint_task(
        self,
        task_id: Optional[str] = None,
    ) -> Optional[RuntimeCheckpointRef]:
        """Return the task's latest durable checkpoint reference."""
        if self.task_runtime is None:
            return None
        resolved = task_id or (
            self._query.task_id if self._query is not None else "")
        if not resolved:
            return None
        return self.task_runtime.checkpoint(resolved)

    def detach_task(self, task_id: Optional[str] = None) -> Optional[TaskAttachment]:
        if self.task_runtime is None:
            return None
        resolved = task_id or (
            self._query.task_id if self._query is not None else "")
        if not resolved:
            return None
        if self._query is not None and self._query.task_id == resolved:
            return self._query.detach()
        return self.task_runtime.attach(resolved)

    def task_events(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1_000,
    ) -> Sequence[Mapping[str, object]]:
        if self.task_runtime is None:
            return ()
        return self.task_runtime.read_events(
            task_id,
            after_sequence=after_sequence,
            limit=limit,
        )

    def verify_task_events(
        self,
        task_id: str,
    ) -> EventLogIntegrityResult:
        if self.task_runtime is None:
            raise RuntimeError("task runtime unavailable")
        return self.task_runtime.verify_events(task_id)

    def compact_task_events(
        self,
        task_id: str,
        policy: TaskEventRetentionPolicy | None = None,
    ) -> TaskEventCompactionResult:
        if self.task_runtime is None:
            raise RuntimeError("task runtime unavailable")
        return self.task_runtime.compact_events(task_id, policy)

    def checkpoint_metrics_summary(
        self,
        task_id: str,
    ) -> CheckpointMetricsSummary:
        if self.task_runtime is None:
            raise RuntimeError("task runtime unavailable")
        return self.task_runtime.checkpoint_metrics_summary(task_id)

    def incremental_checkpoint_decision(
        self,
        task_id: str,
    ) -> IncrementalCheckpointDecision:
        if self.task_runtime is None:
            raise RuntimeError("task runtime unavailable")
        return self.task_runtime.incremental_checkpoint_decision(task_id)

    def prune_recovery_bundles(
        self,
        task_id: str,
        policy: CheckpointRetentionPolicy | None = None,
    ) -> CheckpointPruneResult:
        if self.task_runtime is None:
            raise RuntimeError("task runtime unavailable")
        return self.task_runtime.prune_recovery_bundles(task_id, policy)

    def durable_execution_metrics(self, task_id: str) -> dict[str, object]:
        aggregate = getattr(
            self.durable_execution_metrics_store, "aggregate", None)
        if callable(aggregate):
            return dict(aggregate(task_id))
        return {"task_id": task_id}

    def resolve_workspace_view(
        self,
        workspace_id: str,
        *,
        generation: int = 0,
    ) -> WorkspaceView:
        resolver = self.workspace_view_resolver
        resolve = getattr(resolver, "resolve", None)
        if not callable(resolve):
            raise RuntimeError("Workspace View Resolver unavailable")
        return cast(WorkspaceView, resolve(
            workspace_id,
            generation=generation,
        ))

    async def materialize_workspace_view(
        self,
        view: WorkspaceView,
        destination: str,
    ) -> WorkspaceMaterializationResult:
        materializer = self.workspace_materializer
        materialize = getattr(materializer, "materialize", None)
        if not callable(materialize):
            raise RuntimeError("Workspace Materializer unavailable")
        return cast(
            WorkspaceMaterializationResult,
            await materialize(
                view,
                destination,
                cache=self.shared_workspace_cache,
            ),
        )

    def choose_workspace_storage(
        self,
        requirement: WorkspaceStorageRequirement,
    ) -> WorkspaceStorageDecision:
        policy = self.workspace_storage_policy
        choose = getattr(policy, "choose", None)
        if not callable(choose):
            raise RuntimeError("Workspace Storage Policy unavailable")
        profile = self.workspace_deployment_profile
        available = [WorkspaceBackendKind.LOCAL_FILESYSTEM]
        if bool(getattr(profile, "shared_filesystem_enabled", False)):
            available.append(WorkspaceBackendKind.SHARED_FILESYSTEM)
        if bool(getattr(profile, "remote_object_storage_enabled", False)):
            available.append(WorkspaceBackendKind.OBJECT_STORAGE)
        return cast(
            WorkspaceStorageDecision,
            choose(
                requirement,
                available=tuple(available),
                remote_object_storage_enabled=bool(getattr(
                    profile, "remote_object_storage_enabled", False)),
                shared_filesystem_available=bool(getattr(
                    profile, "shared_filesystem_enabled", False)),
            ),
        )

    def request_branch_publication(
        self,
        proposal: object,
    ) -> object:
        service = self.workspace_publication_service
        request = getattr(service, "request", None)
        if not callable(request):
            raise RuntimeError("Workspace Publication Service unavailable")
        return request(proposal)

    def approve_branch_publication(
        self,
        proposal_id: str,
        *,
        approved_by: str,
        reason: str = "",
    ) -> object:
        service = self.workspace_publication_service
        approve = getattr(service, "approve", None)
        if not callable(approve):
            raise RuntimeError("Workspace Publication Service unavailable")
        return approve(
            proposal_id,
            approved_by=approved_by,
            reason=reason,
        )

    def publish_branch_publication(self, proposal_id: str) -> object:
        service = self.workspace_publication_service
        publish = getattr(service, "publish", None)
        if not callable(publish):
            raise RuntimeError("Workspace Publication Service unavailable")
        return publish(proposal_id)

    def workspace_fencing_metrics(
        self,
        *,
        task_id: str = "",
        workspace_id: str = "",
    ) -> Mapping[str, object]:
        store = self.workspace_fencing_metrics_store
        summary = getattr(store, "summary", None)
        if not callable(summary):
            return {}
        return cast(Mapping[str, object], summary(
            task_id=task_id,
            workspace_id=workspace_id,
        ).to_dict())

    def storage_lifecycle_metrics(
        self,
        *,
        tenant_id: str = "",
    ) -> Mapping[str, object]:
        store = self.storage_lifecycle_metrics_store
        summary = getattr(store, "summary", None)
        if not callable(summary):
            return {}
        return cast(Mapping[str, object], summary(
            tenant_id=tenant_id,
        ).to_dict())

    def attach_task(self, task_id: str) -> Optional[TaskAttachment]:
        if self.task_runtime is None:
            return None
        try:
            return self.task_runtime.attach(task_id)
        except KeyError:
            return None

    async def cancel_task(self, task_id: str) -> bool:
        if self.task_runtime is None:
            return False
        cancelled = await self.task_runtime.cancel(task_id)
        if cancelled:
            await self.bus.emit(TaskStateChanged(
                task_id=task_id,
                state="cancelled",
                previous_state="cancelling",
                reason="task cancel requested",
            ))
        return cancelled

    async def pause_task(self, task_id: str) -> bool:
        if self.task_runtime is None:
            return False
        paused = await self.task_runtime.pause(task_id)
        if paused:
            await self.bus.emit(TaskStateChanged(
                task_id=task_id,
                state="paused",
                previous_state="running",
                reason="task pause requested",
            ))
        return paused

    async def resume_task(self, task_id: str) -> bool:
        if self.task_runtime is None:
            return False
        resumed = await self.task_runtime.resume(task_id)
        if resumed:
            await self.bus.emit(TaskStateChanged(
                task_id=task_id,
                state="queued",
                previous_state="paused",
                reason="task resume requested",
            ))
        return resumed

    async def recover_task(
        self,
        task_id: str,
        *,
        detach: bool = True,
    ) -> QuerySession:
        if self.task_runtime is None:
            raise RuntimeError("Runtime 未配置 task runtime")
        if self.is_running:
            raise RuntimeError("已有任务正在运行")
        self._query = await self.query_engine.recover(
            task_id, detach=detach, session_id=self._session_id)
        self._task = self._query.task
        return self._query

    def compensate_side_effect(
        self,
        task_id: str,
        effect_id: str,
        *,
        succeeded: bool,
        compensation: str = "",
        evidence: Optional[Mapping[str, object]] = None,
    ) -> bool:
        if self.task_runtime is None:
            return False
        try:
            self.task_runtime.update_side_effect(
                task_id,
                effect_id,
                (
                    SideEffectStatus.COMPENSATED
                    if succeeded else SideEffectStatus.COMPENSATION_FAILED
                ),
                compensation=compensation,
                evidence=evidence,
            )
        except KeyError:
            return False
        return True

    def reconcile_side_effect(
        self,
        effect_id: str,
        status: SideEffectStatus | str,
        *,
        evidence: Optional[Mapping[str, object]] = None,
        preflight: Optional[Mapping[str, object]] = None,
    ) -> bool:
        if self.task_runtime is None or self._query is None:
            return False
        confirmed = bool(
            (preflight or {}).get("confirmed")
            or (evidence or {}).get("confirmed")
        )
        if not confirmed or not (evidence or preflight):
            return False
        try:
            self.task_runtime.update_side_effect(
                self._query.task_id,
                effect_id,
                status,
                evidence={
                    **dict(evidence or {}),
                    "confirmed": True,
                    "confirmed_by": "runtime-control",
                },
                preflight=preflight,
            )
        except KeyError:
            return False
        return True


def _pending_side_effect_ids(state: RuntimeTaskState) -> tuple[str, ...]:
    return tuple(
        item.effect_id for item in state.side_effects
        if SideEffectStatus(item.status) in {
            SideEffectStatus.PENDING,
            SideEffectStatus.UNKNOWN,
        }
    )


def _active_count(manager: object | None) -> int:
    if manager is None:
        return 0
    list_jobs = getattr(manager, "list_jobs", None)
    if callable(list_jobs):
        try:
            return sum(
                1 for item in list_jobs()
                if str(getattr(item, "status", ""))
                in {"running", "queued", "pending"}
            )
        except Exception:
            return 0
    status_lines = getattr(manager, "status_lines", None)
    if callable(status_lines):
        try:
            return len(status_lines())
        except Exception:
            return 0
    return 0


def _int_value(value: object, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _float_value(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


def _ratio(value: int, limit: int) -> float:
    return min(1.0, max(0.0, value / limit)) if limit else 0.0


# Public compatibility name retained while callers migrate to the explicit
# Harness/Production Runtime split.
AgentRuntime = HarnessRuntimeFacade


__all__ = ["AgentRuntime", "HarnessRuntimeFacade"]
