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

from krelcode.core.events import EventBus, LoopPhaseChanged, RunStarted, TaskStateChanged
from krelcode.core.event_dispatch import SubscriberPolicy
from krelcode.core.events import AgentEvent
from krelcode.core.context_events import CompactCheckpointCreated, ContextCheckpointCreated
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
from krelcode.contracts.plan import (
    PlanApprovalStatus,
    PlanControlMode,
    PlanNodeStatus,
)
from krelcode.contracts.plan_control import PlanControl
from krelcode.contracts.runtime_task import (
    AcceptanceContractReference,
    RuntimeRetryPolicy,
    RuntimeTask,
    TaskSubmission,
    acceptance_contract_digest,
)
from krelcode.contracts.workflow_execution import PlanWorkflowDispatchPort
from krelcode.contracts.identity import HarnessReleaseIdentity, RuntimeIdentity, RuntimeSandboxBinding
from krelcode.contracts.runtime_state import RuntimeCheckpointRef, RuntimeStateRef, RuntimeTaskState
from krelcode.contracts.runtime_ports import HarnessTurnControlPort, RuntimeSnapshot, RuntimeResourceRegistryPort, RuntimeTaskRuntimePort, RuntimeContinuationPort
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
    SessionCommitPort,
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
from krelcode.contracts.state_pointers import CrossStoreCommitResult
from krelcode.contracts.task_lifecycle import EventLogIntegrityResult, TaskCancelMode, TaskEventCompactionResult, TaskEventRetentionPolicy
from krelcode.contracts.task_lifecycle import TaskContinuation, TaskEventCursor
from krelcode.contracts.task_attachment import TaskAttachment
from krelcode.contracts.side_effects import SideEffectStatus, SideEffectSubmissionCertainty
from krelcode.contracts.workspace_ports import ProjectWorkspaceStorePort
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
from krelcode.contracts.hitl_metrics import (
    HITLMetricsSnapshot,
    build_hitl_metrics,
)
from krelcode.contracts.approval_wake import ApprovalWakePayload
from krelcode.contracts.tool import DurableToolOperation, SideEffectKind
from krelcode.contracts.tool_execution import ToolExecutionResult
from krelcode.contracts.verification import VerificationLevel, VerifierPort
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.query import QueryEngine, QuerySession
from krelcode.decision.agent.turn.entry.query_executor import LoopTurnExecutor
from krelcode.decision.agent.turn.entry.cancel_state import cancel_pending
from krelcode.decision.agent.turn.entry.runtime_adapter import AsyncCloseResource, InlineRuntimeResourceRegistry, as_turn_control
from krelcode.decision.agent.turn.entry.steering_control import interrupt_action, record_directive_event, submit_task_directive
from krelcode.decision.agent.turn.tool.side_effect_runtime import record_side_effect_event
from krelcode.decision.agent.turn.assemble.environment_runtime import EnvironmentRuntimeMixin
from krelcode.decision.agent.turn.assemble.runtime_environment_query import EnvironmentQueryMixin
from krelcode.decision.agent.turn.tool.wait_projection import record_wait_record, resolve_wait_record
from krelcode.decision.agent.turn.assemble.runtime_ports import RuntimeControlPorts, build_runtime_control_ports
from krelcode.decision.agent.turn.tool.wait_executor import WaitRecordExecutor
from krelcode.decision.agent.turn.tool.wait_resume import ResumeProbe, WaitResumeVerifier

from ..model.runtime_capacity import RuntimeCapacityAndMetricsMixin

from ..tool.runtime_wait_control import RuntimeWaitControlMixin

from .runtime_session_validation import RuntimeSessionValidationMixin

class _SubagentRuntimePort(Protocol):
    async def shutdown(self) -> None: ...

class _MCPSupervisorPort(Protocol):
    def status(self) -> Sequence[Mapping[str, object]]: ...
    async def close_all(self) -> None: ...

class _ShellJobsRuntimePort(Protocol):
    async def shutdown(self) -> None: ...

class HarnessRuntimeFacade(
    RuntimeSessionValidationMixin,

    RuntimeWaitControlMixin,

    RuntimeCapacityAndMetricsMixin,
EnvironmentRuntimeMixin, EnvironmentQueryMixin):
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
    plan_workflow: Optional[PlanWorkflowDispatchPort] = None
    _auto_workflow_task: Optional["asyncio.Task[None]"] = None
    _workflow_template: Optional[TaskSubmission] = None
    last_workflow_error: str = ""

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
        session_commit: SessionCommitPort | None = None,
        max_model_phase_restarts: int = 3,
        evidence_lifecycle_store: object | None = None,
        acceptance_evidence_projection: object | None = None,
        release_control: Optional[object] = None,
        release_control_store: Optional[object] = None,
        saga_store: Optional[object] = None,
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
        self.saga_store = saga_store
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
        self.session_commit = session_commit
        self.max_model_phase_restarts = max(
            1, int(max_model_phase_restarts))
        set_evidence_store = getattr(
            self._turn, "set_evidence_lifecycle_store", None)
        if callable(set_evidence_store):
            set_evidence_store(evidence_lifecycle_store)
        set_projection = getattr(
            self._turn, "set_acceptance_evidence_projection", None)
        if callable(set_projection):
            set_projection(acceptance_evidence_projection)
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
            self._record_side_effect_event,
            policy=SubscriberPolicy(
                name=f"side-effect-ledger-{id(self)}",
                timeout_seconds=5.0,
                critical=True,
            ),
        )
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


    def compensation_saga(self, task_id: str) -> object | None:
        """Return the persisted Saga compensation projection for a task."""
        store = self.saga_store
        loader = getattr(store, "load", None)
        if not callable(loader):
            return None
        return cast(object | None, loader(f"task-compensation-{task_id}"))
    @property
    def active_task(self) -> Optional[asyncio.Task[str]]:
        return self._task

    @property
    def is_running(self) -> bool:
        """当前是否有活动 turn（含仍在收尾取消的 turn，见 C-2.2）。"""
        if self._task is not None and not self._task.done():
            return True
        auto = self._auto_workflow_task
        if auto is not None and not auto.done():
            return True
        return cancel_pending(self._query)

    def bind_session(self, session_id: Optional[str]) -> None:
        """绑定持久会话 id；每轮由 AgentLoop 生成新的 turn snapshot。"""
        self._session_id = session_id or ""
        self._turn.bind_session(session_id)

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

    async def dispatch_plan_workflow(
        self,
        control: Optional[PlanControl] = None,
        *,
        template: Optional[TaskSubmission] = None,
    ) -> Optional[PlanControl]:
        """显式把计划的可执行节点提交为 Runtime 子任务（需要注入 driver）。

        节点 turn 通过串行锁复用同一 turn host，避免与父 turn 并发污染历史；
        调用方应在没有活动 turn 时使用（例如等待用户批准 plan_mode 之后）。
        """
        target = control or self._turn.plan_control()
        if target is None:
            return None
        driver = self.plan_workflow
        if driver is None:
            raise RuntimeError("workflow driver 未注入")
        if template is None:
            request = self.loop.application_request
            if request is None:
                raise RuntimeError(
                    "dispatch_plan_workflow 需要 application_request 或 template")
            task = RuntimeTask(
                turn_id="", message=request.goal, application=request)
            template = TaskSubmission(
                name=request.goal,
                task=task,
                acceptance_ref=AcceptanceContractReference(
                    contract_id="workflow-template",
                    digest=acceptance_contract_digest(request.acceptance),
                ),
            )
        if self._workflow_template is None:
            self._workflow_template = template
        updated = await driver.dispatch(target, template=template)
        self._turn.store_plan_control(updated)
        return updated

    def _on_turn_done(self, task: "asyncio.Task[str]") -> None:
        if task.cancelled():
            return
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            return
        try:
            self._schedule_auto_plan_workflow()
        except Exception as error:  # 自动触发失败要可见但不掩盖主流程
            self.last_workflow_error = f"{type(error).__name__}: {error}"

    def schedule_plan_workflow(self) -> bool:
        """手动/审批后触发工作流推进；返回是否真的启动了自动任务。"""
        self._schedule_auto_plan_workflow()
        auto = self._auto_workflow_task
        return auto is not None and not auto.done()

    def _schedule_auto_plan_workflow(self) -> None:
        """父 turn 完成后，若有可执行计划就绪节点则自动推进工作流。"""
        if self.plan_workflow is None:
            return
        control = self._turn.plan_control()
        if control is None:
            return
        approval = PlanApprovalStatus(control.approval)
        mode = PlanControlMode(control.mode)
        executable = mode is PlanControlMode.PLANNER_EXECUTOR or (
            mode is PlanControlMode.PLAN_MODE
            and approval is PlanApprovalStatus.APPROVED)
        if not executable or approval is PlanApprovalStatus.PENDING:
            return
        if not any(
            node.status is PlanNodeStatus.PENDING for node in control.nodes
        ):
            return
        current = self._auto_workflow_task
        if current is not None and not current.done():
            return
        self._auto_workflow_task = asyncio.get_running_loop().create_task(
            self._run_auto_plan_workflow())

    async def _run_auto_plan_workflow(self) -> None:
        try:
            for _ in range(16):
                updated = await self.dispatch_plan_workflow()
                if updated is None:
                    break
                active_ids = [
                    node.runtime_task_id for node in updated.nodes
                    if node.runtime_task_id and node.status is PlanNodeStatus.IN_PROGRESS]
                if not active_ids:
                    break
                for task_id in active_ids:
                    try:
                        await self._wait_plan_task(task_id)
                    except Exception as error:
                        # 节点失败/等待异常不终止工作流：下一轮 reconcile 分支策略
                        self.last_workflow_error = f"{type(error).__name__}: {error}"
        except Exception as error:
            self.last_workflow_error = f"{type(error).__name__}: {error}"
        finally:
            self._auto_workflow_task = None

    async def _wait_plan_task(self, task_id: str) -> None:
        runtime = self.task_runtime
        if runtime is None:
            return
        wait = getattr(runtime, "wait", None)
        if callable(wait):
            await wait(task_id)
            return
        terminal = {"completed", "failed", "cancelled", "timed_out", "interrupted"}
        for _ in range(600):
            state = runtime.inspect(task_id)
            raw = getattr(state, "status", "")
            if str(getattr(raw, "value", raw)) in terminal:
                return
            await asyncio.sleep(0.05)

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
        self._task.add_done_callback(self._on_turn_done)
        return self._query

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
        auto = self._auto_workflow_task
        if auto is not None and not auto.done():
            auto.cancel()
            await asyncio.gather(auto, return_exceptions=True)
            self._auto_workflow_task = None
            return True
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

# re-exported from .capacity_values (public surface preserved)
from ..model.capacity_values import (
    _active_count as _active_count,
    _float_value as _float_value,
    _int_value as _int_value,
    _ratio as _ratio,
)

# Public compatibility name retained while callers migrate to the explicit
# Harness/Production Runtime split.
AgentRuntime = HarnessRuntimeFacade

__all__ = ["AgentRuntime", "HarnessRuntimeFacade"]
