"""AgentLoop：整个系统的心脏。

只依赖 LLMProvider / ToolRegistry / ApprovalPolicy / EventBus 四个端口。
- 同批只读 tool_calls 并行、写操作串行，结果按原序回填
- 卡死检测、重复失败守卫与最大步数守卫
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from itertools import count
from typing import Any, Awaitable, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Protocol, Sequence, cast

from krelcode.core.hooks import HookPort, HookResult
from krelcode.core.interactions import UserInputPort
from krelcode.core.redact import SecretRedactor
from krelcode.core.context_usage import ContextUsageSnapshot
from krelcode.core.events import (
    AgentEvent,
    ErrorOccurred,
    EventBus,
    HookTriggered,
    ModelRouteSelected,
    QueryPhaseChanged,
    RunStarted,
    TaskStateChanged,
)
from krelcode.core.messages import ImageRef, Message, ToolCall, ToolResultBlock
from krelcode.llm.base import LLMProvider, PreparedLLMRequest, ToolSpec
from krelcode.contracts import (
    AcceptanceEvaluatorPort,
    KnowledgeServicePort,
    StorageAccessScope,
    UsageAttribution,
    stable_project_id,
)
from krelcode.contracts.gateway import GatewayContext
from krelcode.contracts.gateway_routing_policy import (
    RoutingTaskState,
    StepEvidenceSource,
    StepRoutingOutcome,
    StepScoreStatus,
)
from krelcode.contracts.evidence_lifecycle import EvidenceLifecycleStorePort
from krelcode.contracts.artifact import ArtifactStorePort
from krelcode.contracts.external_event import ExternalEventPort
from krelcode.contracts.application import (
    ApplicationRequest,
    ApplicationRequestFactory,
    TaskBudget,
)
from krelcode.contracts.agent import AgentContract
from krelcode.contracts.loop import Observation, VerificationGap, WaitCondition
from krelcode.contracts.middleware import LoopMiddlewarePort
from krelcode.contracts.verification import VerificationLevel, VerifierPort
from krelcode.contracts.acceptance import AcceptanceResult
from krelcode.agent.context.attachments import ContextAttachment, ContextAttachmentDiff, ContextAttachmentKind
from krelcode.agent.context.compression import ContextManager
from krelcode.agent.context.context_assembler import ContextAssembler
from krelcode.agent.context.workspace import WorkspaceContext
from krelcode.agent.context.context_source import ContextAssembly, RetrievedMemoryContextSource, default_context_sources
from krelcode.agent.turn.dependencies import AgentDependencies
from krelcode.agent.context.context_cache_ledger import ContextCacheLedger
from krelcode.agent.turn.context_turn import ContextTurnCoordinator
from krelcode.agent.turn.contract_gate import (
    evaluate_contract_acceptance,
    preflight_agent_contract,
    validate_agent_contract_inputs,
)
from krelcode.agent.turn.direct_tool import execute_direct_tool
from krelcode.agent.turn.limits import max_steps_reached_text
from krelcode.agent.turn.intent import TurnIntent, infer_turn_intent
from krelcode.agent.turn.model_turn import (
    LLMTurnResult,
    ModelTurnExecutor,
)
from krelcode.agent.turn.loop_state import AgentLoopStateMachine
from krelcode.agent.turn.middleware import LoopMiddlewarePipeline
from krelcode.agent.turn.middleware_commit import MiddlewareHostMixin
from krelcode.agent.turn.loop_control import before_tool_execution, bind_loop_state, enter_waiting, record_observation, record_turn_error, record_verification_gaps, resume_waiting
from krelcode.agent.turn.capability_lock import build_task_capability_lock
from krelcode.safety.tool_definition_trust import ToolDefinitionTrustStore
from krelcode.agent.turn.planning import PlanControlPolicy
from krelcode.agent.prompt.prompt_assembler import PromptAssembler
from krelcode.agent.prompt.prompt_surface import PromptSurfaceRegistry, main_prompt_surface
from krelcode.agent.turn.reminders import (
    ReminderCatalog,
    ReminderSelection,
    default_reminder_catalog,
)
from krelcode.agent.turn.tool_pool import TurnToolPool
from krelcode.agent.context.tool_microcompact import MicrocompactReport, ToolMicrocompactor
from krelcode.agent.turn.tool_turn import ToolBatchExecutor
from krelcode.agent.turn.tool_interactions import request_tool_user_input
from krelcode.agent.turn.steering_runtime import (
    STEERING_PREFIX,
    consume_steering_queue,
)
from krelcode.agent.turn.runtime_ports import (
    CompactCheckpointStorePort,
    ContextManagerPort,
    ContextTurnHostPort,
    LoopRunnerHostPort,
    ModelTurnHostPort,
    ToolTurnHostPort,
    effective_turn_limits,
)
from krelcode.agent.turn.runtime_state import AgentRuntimeState, RuntimeStateHost
from krelcode.agent.turn.runtime_composition import build_agent_services
from krelcode.agent.turn.routing import (
    HarnessRoutingTracker,
    task_family_key,
)
from krelcode.agent.turn.runtime_services import MediaMemoryServicePort
from krelcode.agent.turn.media_turn import ingest_user_images_for_turn
from krelcode.agent.context.working_context import WorkingContextSnapshot, WorkingContextStore
from krelcode.agent.context.working_context_source import WorkingContextSource
from krelcode.agent.turn.workflows import TaskWorkflowSelection, select_task_workflow
from krelcode.governance.authority_lifecycle import ingest_acceptance_evidence
from krelcode.safety.policy import ApprovalPolicy
from krelcode.contracts.tool import RuntimeSnapshot, ToolContext, ToolResult, TurnAbortSignal
from krelcode.contracts.tool import DurableToolOperation
from krelcode.contracts.tool_execution import ExecutionRuntimePort, ToolExecutionResult
from krelcode.contracts.model_phase import ModelPhaseRecord
from krelcode.contracts.tool_invocation import ModelToolDispatch
from krelcode.tools.registry import ToolRegistry

DEFAULT_MAX_STEPS = 64
INTERRUPTED_NOTE = "[已被用户中止]"

class _AsyncClosePort(Protocol):
    async def close(self) -> None: ...


class _DerivedViewRuntimePort(Protocol):
    state_object_catalog: object | None


class AgentLoop(MiddlewareHostMixin, RuntimeStateHost):
    """Turn orchestration facade.

    Model streaming, context assembly and tool batch execution live in
    dedicated executors.  This class owns only turn sequencing, lifecycle
    guards and the backwards-compatible public surface.
    """

    _DEPENDENCY_ATTRS = frozenset({
        "llm", "execution_runtime", "tool_context", "policy", "bus", "max_steps",
        "repeat_failure_limit", "context_manager", "tool_output_inline_limit",
        "token_budget", "redactor", "working_context_store", "tool_microcompactor", "context_assembler", "prompt_assembler",
        "reminder_catalog", "compact_checkpoint_store",
        "runtime_snapshot_provider", "hook_port", "user_input_port",
        "step_gate",
    })

    def __init__(
        self,
        llm: LLMProvider,
        registry: ToolRegistry,
        tool_context: ToolContext,
        policy: Optional[ApprovalPolicy] = None,
        bus: Optional[EventBus] = None,
        system_prompt: str = "",
        max_steps: int = DEFAULT_MAX_STEPS,
        repeat_failure_limit: int = 3,
        context_manager: Optional[ContextManager] = None,
        tool_output_inline_limit: int = 12_000,
        token_budget: Optional[int] = None,
        context_assembler: Optional[ContextAssembler] = None,
        prompt_assembler: Optional[PromptAssembler] = None,
        redactor: Optional[SecretRedactor] = None,
        runtime_snapshot_provider: Optional[
            Callable[[RuntimeSnapshot], RuntimeSnapshot]
        ] = None,
        hook_port: Optional[HookPort] = None,
        user_input_port: Optional[UserInputPort] = None,
        step_gate: Optional[Callable[[], Awaitable[None]]] = None,
        working_context_store: Optional[WorkingContextStore] = None,
        tool_microcompactor: Optional[ToolMicrocompactor] = None,
        compact_checkpoint_store: Optional[CompactCheckpointStorePort] = None,
        knowledge: Optional[KnowledgeServicePort] = None,
        today_provider: Optional[Callable[[], str]] = None,
        reminder_catalog: Optional[ReminderCatalog] = None,
        execution_runtime: Optional[ExecutionRuntimePort] = None,
        artifact_store: Optional[ArtifactStorePort] = None,
        media_memory: Optional[MediaMemoryServicePort] = None,
        external_events: Optional[ExternalEventPort] = None,
        middleware_pipeline: Optional[LoopMiddlewarePort] = None,
        verification_ports: Optional[Mapping[VerificationLevel | str, VerifierPort]] = None,
        evidence_lifecycle_store: Optional[EvidenceLifecycleStorePort] = None,
    ) -> None:
        if external_events is not None:
            tool_context = replace(
                tool_context,
                services=replace(
                    tool_context.services,
                    external_events=external_events,
                ),
            )
        self._runtime_state = AgentRuntimeState()
        self.services = build_agent_services(
            llm=llm,
            registry=registry,
            tool_context=tool_context,
            policy=policy,
            bus=bus,
            redactor=redactor,
            hook_port=hook_port,
            user_input_port=user_input_port,
            system_prompt=system_prompt,
            context_manager=context_manager,
            context_assembler=context_assembler,
            prompt_assembler=prompt_assembler,
            working_context_store=working_context_store,
            tool_microcompactor=tool_microcompactor,
            compact_checkpoint_store=compact_checkpoint_store,
            reminder_catalog=reminder_catalog,
            knowledge=knowledge,
            registry_provider=lambda: self.services.prompt.registry,
            execution_runtime=execution_runtime,
            artifact_store=artifact_store,
        )
        self.services.session.media_memory = media_memory

        # Non-service executor dependencies remain explicit attributes.
        self.max_steps = max_steps
        self.repeat_failure_limit = repeat_failure_limit
        self.tool_output_inline_limit = tool_output_inline_limit
        self.token_budget = token_budget
        self.services.core.runtime_snapshot_provider = runtime_snapshot_provider
        self.step_gate = step_gate
        self.compact_scheduler: Optional[_AsyncClosePort] = None
        self.memory_dream_scheduler: Optional[_AsyncClosePort] = None
        self.memory_dream: Optional[object] = None
        self.derived_view_runtime: _DerivedViewRuntimePort | None = None
        self.acceptance_evaluator: Optional[AcceptanceEvaluatorPort] = None
        self.middleware_pipeline: LoopMiddlewarePort = middleware_pipeline or LoopMiddlewarePipeline()
        self.verification_ports = dict(verification_ports or {})
        self.evidence_lifecycle_store = evidence_lifecycle_store
        self.routing_tracker = HarnessRoutingTracker()
        self._routing_state_sink: Optional[
            Callable[[RoutingTaskState], Awaitable[None]]
        ] = None
        self._last_gateway_route_decision_id = ""
        self._routing_persist_scheduled = False
        self._routing_persistence_tasks: set[asyncio.Task[None]] = set()
        self._model_phase_recorder: Optional[
            Callable[[ModelPhaseRecord], Awaitable[None]]
        ] = None
        self._durable_operation_recorder: Optional[
            Callable[
                [ToolCall, DurableToolOperation],
                Awaitable[None],
            ]
        ] = None
        self._tool_invocation_result_recorder: Optional[
            Callable[
                [ToolCall, ToolExecutionResult],
                Awaitable[None],
            ]
        ] = None
        self._pending_tool_dispatch_loader: Optional[
            Callable[[int], Awaitable[ModelToolDispatch | None]]
        ] = None

        # Mutable state is initialized by AgentRuntimeState.  Only constructor
        # inputs override the typed defaults here.
        self.runtime_state.context.context_engine = str(
            getattr(self.services.context.assembler, "engine", "v3") or "v3")
        self.runtime_state.turn.turn_tool_context = tool_context
        self.runtime_state.turn.history = (
            [Message.system(system_prompt)] if system_prompt else []
        )

        self.dependencies = AgentDependencies(
            llm=self.services.core.llm,
            control_plane=self.services.core.control_plane,
            execution_runtime=self.services.core.execution_runtime,
            tool_context=self.services.core.tool_context,
            bus=self.services.core.bus,
            context_manager=cast(
                ContextManagerPort, self.services.context.manager),
            context_assembler=self.services.context.assembler,
            prompt_assembler=self.services.prompt.assembler,
            working_context_store=self.services.context.working_context,
            tool_microcompactor=self.services.context.tool_microcompactor,
            compact_checkpoint_store=self.services.context.compact_checkpoint,
            reminder_catalog=self.services.context.reminder_catalog,
            policy=self.services.core.policy,
            redactor=self.services.core.redactor,
            runtime_snapshot_provider=self.runtime_snapshot_provider,
            hook_port=self.services.core.hook_port,
            user_input_port=self.services.core.user_input_port,
            step_gate=self.step_gate,
            artifact_store=artifact_store,
            media_memory=media_memory,
            middleware_pipeline=self.middleware_pipeline,
            verification_ports=self.verification_ports,
            today_provider=today_provider,
            tool_output_inline_limit=self.tool_output_inline_limit,
            repeat_failure_limit=self.repeat_failure_limit,
            max_steps=self.max_steps,
            token_budget=self.token_budget,
        )
        if self.dependencies.tool_definition_trust is None:
            self.dependencies.tool_definition_trust = ToolDefinitionTrustStore(
                self.tool_context.workspace_root
                / ".krelcode" / "security" / "tool-definitions.json"
            )
        self.context_coordinator = ContextTurnCoordinator(
            cast(ContextTurnHostPort, self), self.dependencies)
        self.tool_executor = ToolBatchExecutor(
            cast(ToolTurnHostPort, self), self.dependencies)
        self.model_executor = ModelTurnExecutor(
            cast(ModelTurnHostPort, self),
            self.dependencies,
            self.context_coordinator,
            self.tool_executor,
        )

        if self.services.context.manager is not None:
            self.services.context.manager.rebuild_state(self.history)
        self.context_coordinator.sync_mode_permission_contract()

    async def _emit(self, event: AgentEvent) -> None:
        trace = getattr(self, "observability_trace_context", None)
        if trace is not None and not event.trace_id:
            event = replace(
                event,
                trace_id=str(getattr(trace, "trace_id", "") or ""),
            )
        previous_state = self._routing_state_key()
        outcomes = self.routing_tracker.observe(event)
        for outcome in outcomes:
            self._record_step_routing_outcome(outcome)
        await self.services.core.bus.emit(event)
        if self._routing_state_key() != previous_state:
            await self._notify_routing_state_changed()

    def _routing_state_key(self) -> tuple[object, ...]:
        state = self.routing_tracker.state()
        pin = state.turn_model_pin
        return (
            state.cache_epoch,
            state.cache_epoch_reason,
            state.task_family,
            pin.route_decision_id if pin is not None else "",
            pin.model_alias if pin is not None else "",
        )

    def _record_step_routing_outcome(
        self,
        outcome: StepRoutingOutcome,
    ) -> None:
        record = getattr(
            self.dependencies.llm, "record_step_outcome", None)
        if callable(record):
            record(outcome)

    async def _notify_routing_state_changed(self) -> None:
        if self._routing_state_sink is None:
            return
        await self._routing_state_sink(self.routing_tracker.state())

    def set_routing_state_sink(
        self,
        sink: Optional[
            Callable[[RoutingTaskState], Awaitable[None]]
        ],
    ) -> None:
        self._routing_state_sink = sink

    def set_model_phase_recorder(
        self,
        recorder: Optional[
            Callable[[ModelPhaseRecord], Awaitable[None]]
        ],
    ) -> None:
        self._model_phase_recorder = recorder

    async def record_model_phase(
        self,
        record: ModelPhaseRecord,
    ) -> None:
        if self._model_phase_recorder is not None:
            await self._model_phase_recorder(record)

    def set_durable_operation_recorder(
        self,
        recorder: Optional[
            Callable[
                [ToolCall, DurableToolOperation],
                Awaitable[None],
            ]
        ],
    ) -> None:
        self._durable_operation_recorder = recorder

    async def _record_durable_tool_operation(
        self,
        tool_call: ToolCall,
        operation: DurableToolOperation,
    ) -> None:
        if self._durable_operation_recorder is not None:
            await self._durable_operation_recorder(tool_call, operation)

    def set_tool_invocation_result_recorder(
        self,
        recorder: Optional[
            Callable[
                [ToolCall, ToolExecutionResult],
                Awaitable[None],
            ]
        ],
    ) -> None:
        self._tool_invocation_result_recorder = recorder

    async def _record_tool_invocation_result(
        self,
        tool_call: ToolCall,
        result: ToolExecutionResult,
    ) -> None:
        if self._tool_invocation_result_recorder is not None:
            await self._tool_invocation_result_recorder(tool_call, result)

    def set_pending_tool_dispatch_loader(
        self,
        loader: Optional[
            Callable[[int], Awaitable[ModelToolDispatch | None]]
        ],
    ) -> None:
        self._pending_tool_dispatch_loader = loader

    async def load_pending_tool_dispatch(
        self,
        step: int,
    ) -> ModelToolDispatch | None:
        if self._pending_tool_dispatch_loader is None:
            return None
        return await self._pending_tool_dispatch_loader(step)

    def restore_model_routing_state(
        self,
        state: RoutingTaskState | Mapping[str, object],
    ) -> None:
        resolved = (
            state if isinstance(state, RoutingTaskState)
            else RoutingTaskState.from_mapping(state)
        )
        self.routing_tracker.restore(resolved)
        restore = getattr(
            self.dependencies.llm, "restore_turn_model_pin", None)
        if callable(restore) and resolved.turn_model_pin is not None:
            restore(resolved.turn_model_pin)

    def mark_model_routing_cache_epoch(self, reason: str) -> None:
        self.routing_tracker.advance_cache_epoch(reason)

    def record_user_routing_feedback(
        self,
        accepted: bool,
        *,
        comment: str = "",
    ) -> StepRoutingOutcome | None:
        step = self.routing_tracker.current_step
        if step is None or not self.routing_tracker.task_id:
            return None
        step.status = (
            StepScoreStatus.ACCEPTED
            if accepted else StepScoreStatus.REJECTED
        )
        step.evidence_source = StepEvidenceSource.USER_FEEDBACK
        step.metadata["feedback_comment"] = str(comment or "")[:500]
        outcome = self.routing_tracker.current_outcome()
        if outcome is None:
            return None
        self._record_step_routing_outcome(outcome)
        return outcome
    def reset(self) -> None:
        """Clear history while preserving the system prompt."""
        self.history = (
            self.history[:1]
            if self.history and self.history[0].role == "system" else []
        )
        self._turn_intent = TurnIntent()
        self._turn_workflow = None
        self._turn_reminder_selection = None
        self._turn_requested_reminder_ids = ()
        self.last_reminder_selection = None
        self.context_coordinator.reset()
        self.services.context.working_context.clear()
    def rebuild_working_context(self) -> WorkingContextSnapshot:
        """Rebuild session-scoped working facts after resume/fork/rewind."""
        snapshot = self.services.context.working_context.rebuild_from_history(
            self.history)
        if self.services.context.manager is not None:
            self.services.context.manager.rebuild_state(self.history)
        return snapshot
    async def refresh_workspace_context(self) -> WorkspaceContext:
        return await self.context_coordinator.refresh_workspace_context()
    def sync_context_attachments(
        self,
        *,
        include_environment: bool = True,
        include_catalogs: bool = True,
        include_mcp: bool = True,
        include_contract: bool = True,
        include_reminders: bool = True,
    ) -> ContextAttachmentDiff:
        return self.context_coordinator.sync_context_attachments(
            include_environment=include_environment,
            include_catalogs=include_catalogs,
            include_mcp=include_mcp,
            include_contract=include_contract,
            include_reminders=include_reminders,
        )
    def _sync_mode_permission_contract(self) -> None:
        self.context_coordinator.sync_mode_permission_contract()
    def _sync_catalog_attachment(
        self,
        kind: ContextAttachmentKind,
        manager: object | None,
        builder: Callable[
            [object, Optional[ContextAttachment]], Optional[ContextAttachment]
        ],
    ) -> None:
        self.context_coordinator._sync_catalog_attachment(kind, manager, builder)

    def add_runtime_context(self, contents: Iterable[str], source: str = "hook") -> int:
        """注入不写入历史快照的运行时上下文（SessionStart/Compact Hook）。"""
        added = 0
        current_chars = sum(len(item) for item in self.runtime_context)
        for content in contents:
            text = str(content).strip()
            if not text or current_chars >= 16_000:
                continue
            remaining = 16_000 - current_chars
            clipped = text[:remaining]
            self.runtime_context.append(clipped)
            current_chars += len(clipped)
            added += 1
        return added

    # -- 对外主入口 -----------------------------------------------------------

    async def run_turn(
        self,
        user_input: str,
        images: Optional[list[ImageRef]] = None,
        *,
        turn_id: Optional[str] = None,
        tool_allowlist: Optional[list[str]] = None,
        reminder_ids: Optional[Iterable[str]] = None,
        application_request: Optional[ApplicationRequest] = None,
        agent_contract: Optional[AgentContract] = None,
    ) -> str:
        """QueryEngine 的窄入口；允许 runner 替换 ``run`` 时仍传入 turn id。"""
        if agent_contract is not None:
            validate_agent_contract_inputs(
                agent_contract,
                user_input,
                tuple(images or ()),
            )
        self._begin_turn(
            turn_id,
            tool_allowlist=tool_allowlist,
            reminder_ids=reminder_ids,
            application_request=application_request or (
                ApplicationRequestFactory.from_input_source(
                    "headless",
                    goal=user_input or "[image attachment]",
                )
            ),
            agent_contract=agent_contract,
        )
        self._turn_prepared = True
        try:
            return await self.run(user_input, images=images)
        finally:
            self._turn_prepared = False

    async def execute_direct_tool(
        self,
        name: str,
        arguments: Dict[str, object],
        *,
        turn_id: Optional[str] = None,
    ) -> ToolResult:
        """Execute one tool outside a model turn while preserving all guards.

        REPL shortcuts such as ``!command`` use this narrow entry.  It applies
        the same runtime snapshot, dynamic tool pool, schema validation, Hooks,
        approval policy and Sandbox context as normal tool calls, but never
        appends either the invocation or its result to model history.
        """
        return await execute_direct_tool(
            self, name, arguments, turn_id=turn_id)

    async def run(
        self,
        user_input: str,
        images: Optional[list[ImageRef]] = None,
        *,
        turn_id: Optional[str] = None,
        tool_allowlist: Optional[list[str]] = None,
        reminder_ids: Optional[Iterable[str]] = None,
        application_request: Optional[ApplicationRequest] = None,
        agent_contract: Optional[AgentContract] = None,
    ) -> str:
        """处理一轮用户输入：内部可能经历多次 LLM 调用与工具执行。

        images: 可选 ImageRef 列表（@图片附件），挂在 user 消息上由
        provider adapter 转成各自的多模态 wire 格式。
        被 cancel 时（REPL /stop）：消毒历史（弹掉不配对的尾部消息），
        若结尾是未答完的 user 消息则补一条中止说明（保角色交替），再重抛。
        """
        if not self._turn_prepared:
            if agent_contract is not None:
                validate_agent_contract_inputs(
                    agent_contract,
                    user_input,
                    tuple(images or ()),
                )
            self._begin_turn(
                turn_id,
                tool_allowlist=tool_allowlist,
                reminder_ids=reminder_ids,
                application_request=application_request or (
                    ApplicationRequestFactory.from_input_source(
                        "headless",
                        goal=user_input or "[image attachment]",
                    )
                ),
                agent_contract=agent_contract,
            )
        if self.pending_context_refresh:
            await self.refresh_workspace_context()
        # Keep the last completed request visible until this turn's first
        # request is assembled.  ``_llm_turn`` rotates it into
        # ``previous_context_snapshot`` so /context cache can compare stable
        # prefixes across turn boundaries as well as across tool steps.
        self.history.append(Message.user(user_input, images=images or None))
        self._failure_counts, self._token_total = {}, 0
        max_steps, token_budget = effective_turn_limits(self.application_request, self.max_steps, self.token_budget)
        self._turn_intent = infer_turn_intent(
            self.services.core.tool_context.workspace_root, user_input)
        self._turn_workflow = select_task_workflow(
            user_input, intent=self._turn_intent)
        attribution = self.usage_attribution()
        task_type = (
            self._turn_workflow.task_type.value
            if self._turn_workflow is not None else "general"
        )
        self.routing_tracker.set_task_context(
            task_type=task_type,
            task_family=task_family_key(
                project_id=attribution.project_id,
                task_type=task_type,
                workspace_id=attribution.workspace_id,
            ),
        )
        self.services.context.working_context.begin_turn(
            self._current_turn_id, user_input)
        # 一轮只构建一次：后续每个模型 step 和每次工具执行共用同一份能力快照。
        self._active_tool_pool = TurnToolPool(
            self.services.core.registry,
            intent=self._turn_intent,
            runtime=self._turn_tool_context.runtime,
        )
        skill_manager = getattr(self, "skill_manager", None)
        self.task_capability_lock = build_task_capability_lock(
            task_id=(
                self.current_task_id or self._current_turn_id),
            turn_id=self._current_turn_id,
            session_id=(
                self._turn_tool_context.runtime.session_id or ""),
            runtime_release=self.runtime_release,
            prompt_resolution=self.prompt_profile_resolution,
            provider=str(
                getattr(self.services.core.llm, "name", "") or ""),
            model=str(
                getattr(self.services.core.llm, "model", "") or ""),
            tools=self._active_tool_pool.catalog_entries(),
            skills=(
                skill_manager.list()
                if skill_manager is not None
                and callable(getattr(skill_manager, "list", None))
                else ()
            ),
        )
        self._select_turn_reminders()
        await self._emit(RunStarted(
            user_input, turn_id=self._current_turn_id,
            **self.runtime_state.turn.run_correlation(
                self._turn_tool_context.runtime.session_id or ""),
            application=(self.application_request.to_dict() if self.application_request is not None else {}),
            agent_contract=(
                self.agent_contract.to_dict()
                if self.agent_contract is not None else {}),
            workflow=(
                {
                    "id": self._turn_workflow.definition.id,
                    "title": self._turn_workflow.definition.title,
                    "version": self._turn_workflow.definition.version,
                    "definition_hash": (
                        self._turn_workflow.definition.definition_hash),
                    "task_type": self._turn_workflow.task_type.value,
                    "confidence": self._turn_workflow.classification.confidence,
                    "signals": list(self._turn_workflow.classification.signals),
                }
                if self._turn_workflow is not None else {}
            ),
            trace_links=tuple(
                getattr(self, "pending_trace_links", ()) or ()),
        ))
        self.pending_trace_links = ()
        await self._emit(TaskStateChanged(
            task_id=self.current_task_id,
            state="running",
            reason="harness turn started",
            turn_id=self._current_turn_id,
        ))
        if self.agent_contract is not None:
            await preflight_agent_contract(
                self.tool_context,
                self.agent_contract,
                self.dependencies.control_plane,
                self._emit,
            )
        await self._emit(QueryPhaseChanged(
            "awaiting_model", "等待模型响应"))
        await self.run_lifecycle_hook(
            "user_prompt_submit",
            {"prompt": user_input[:12_000]},
        )
        # Multimodal preparation is part of the normal turn lifecycle.  Emit
        # the same running/waiting states before it so images do not appear
        # idle while media indexing runs ahead of the first model request.
        await ingest_user_images_for_turn(
            self, user_input, images or ())

        from krelcode.agent.turn.loop_runner import TurnLoopRunner
        return await TurnLoopRunner(
            cast(LoopRunnerHostPort, self),
            turn_id=self._current_turn_id,
            max_steps=max_steps,
            token_budget=token_budget,
            budget_model=str(
                getattr(self.services.core.llm, "model", "") or ""),
        ).run()

    def _begin_turn(
        self,
        turn_id: Optional[str],
        *,
        tool_allowlist: Optional[list[str]] = None,
        reminder_ids: Optional[Iterable[str]] = None,
        application_request: Optional[ApplicationRequest] = None,
        agent_contract: Optional[AgentContract] = None,
    ) -> None:
        resolved_turn_id = turn_id or f"turn-{next(self._turn_counter)}"
        self._current_turn_id = resolved_turn_id
        self.current_action_id = ""
        self.task_capability_lock = None
        self._turn_workflow = None
        self._turn_reminder_selection = None
        self._turn_requested_reminder_ids = tuple(dict.fromkeys(
            str(item).strip()
            for item in (reminder_ids or ())
            if str(item).strip()
        ))
        self.application_request = application_request
        self.agent_contract = agent_contract
        self._turn_abort_signal = TurnAbortSignal()
        snapshot = self.services.core.tool_context.runtime
        if self.runtime_snapshot_provider is not None:
            snapshot = self.runtime_snapshot_provider(snapshot)
        snapshot = replace(
            snapshot, turn_id=resolved_turn_id,
            tool_allowlist=frozenset(tool_allowlist)
            if tool_allowlist is not None else snapshot.tool_allowlist)
        plan_control_mode = PlanControlPolicy().select_mode(application_request, permission_mode=snapshot.permission_mode)
        self._turn_tool_context = replace(
            self.services.core.tool_context,
            runtime=snapshot,
            abort=self._turn_abort_signal,
            plan_control_mode=plan_control_mode,
        )

    async def _bind_loop_state_machine(self, state: AgentLoopStateMachine) -> None:
        await bind_loop_state(self, state)

    async def _before_tool_execution(self, tool_call: ToolCall) -> None: await before_tool_execution(self, tool_call)

    async def _record_observation(self, observation: Observation) -> None: await record_observation(self, observation)

    async def _enter_waiting(self, condition: WaitCondition) -> None: await enter_waiting(self, condition)

    async def _resume_waiting(self, request_id: str) -> None:
        await resume_waiting(self, request_id)

    async def _record_verification_gaps(
        self,
        gaps: tuple[VerificationGap, ...],
        attempt: int,
    ) -> None:
        await record_verification_gaps(
            self,
            gaps,
            attempt,
            working_context=self.services.context.working_context,
        )

    async def _record_turn_error(self, text: str, source: str) -> None:
        await record_turn_error(
            self,
            text,
            source,
            working_context=self.services.context.working_context,
        )

    async def request_user_input(
        self,
        prompt: str,
        options: tuple[str, ...] = (),
        *,
        allow_free_text: bool = True,
    ) -> Optional[str]:
        return await request_tool_user_input(
            self, self.dependencies, prompt, options, allow_free_text)

    async def _evaluate_acceptance(
        self,
        text: str,
    ) -> Optional[AcceptanceResult]:
        grant = self.tool_context.runtime.capability_grant
        principal = self.tool_context.principal
        enterprise_policy = getattr(self, "enterprise_policy", None)
        attribution = self.usage_attribution()
        artifact_scope = StorageAccessScope(
            tenant_id=attribution.tenant_id,
            principal_id=attribution.principal_id,
            project_id=attribution.project_id,
            workspace_id=attribution.workspace_id,
            agent_id=attribution.agent_id,
            session_id=str(self.tool_context.runtime.session_id or ""),
            task_id=attribution.task_id,
            execution_id=str(self.tool_context.runtime.turn_id or ""),
            strict=bool(getattr(enterprise_policy, "enabled", False)),
        )
        result = await evaluate_contract_acceptance(
            contract=self.agent_contract,
            request=self.application_request,
            evaluator=self.acceptance_evaluator,
            final_response=text,
            history=self.history,
            workspace_root=self.tool_context.workspace_root,
            artifact_store=self.services.core.artifact_store,
            emit=self._emit,
            turn_id=self._current_turn_id,
            verification_ports=self.verification_ports,
            plan_control=self._turn_tool_context.plan_control,
            artifact_scope=artifact_scope,
        )
        if result is not None and self.evidence_lifecycle_store is not None:
            ingest_acceptance_evidence(
                self.evidence_lifecycle_store,
                task_id=(
                    attribution.task_id
                    or self.current_runtime_execution_id
                    or self.current_task_id
                ),
                result=result,
            )
        return result

    def usage_attribution(self) -> UsageAttribution:
        grant = self.tool_context.runtime.capability_grant
        metadata = getattr(grant, "metadata", {})
        principal = self.tool_context.principal
        workflow = self.current_task_workflow()
        return UsageAttribution(
            principal_id=str(
                getattr(principal, "subject", "") or
                getattr(principal, "principal_id", "") or
                "local"
            ),
            tenant_id=str(getattr(grant, "tenant_id", "") or ""),
            organization_id=str(
                getattr(principal, "organization_id", "")
                or (
                    metadata.get("organization_id", "")
                    if isinstance(metadata, Mapping) else ""
                )
            ),
            project_id=stable_project_id(
                self.tool_context.workspace_root,
                str(metadata.get("project_id", ""))
                if isinstance(metadata, Mapping) else "",
            ),
            workspace_id=str(self.tool_context.runtime.workspace_id or ""),
            agent_id=str(
                metadata.get("agent_id", "")
                if isinstance(metadata, Mapping) else ""
            ),
            workload_id=str(
                metadata.get("workload_id", "")
                if isinstance(metadata, Mapping) else ""
            ),
            task_id=str(getattr(grant, "task_id", "") or ""),
            task_type=(
                workflow.task_type.value if workflow is not None else ""
            ),
        )

    def _select_turn_reminders(self) -> ReminderSelection:
        return self.context_coordinator.select_turn_reminders()

    def _current_context_usage_ratio(self) -> float:
        return self.context_coordinator.current_context_usage_ratio()

    def invalidate_tool_pool(self) -> None:
        """Rebuild capabilities after a permission change, retaining valid loads."""
        current = self._active_tool_pool
        self.runtime_state.turn.active_tool_pool = (
            current.rebuild(
                intent=self._turn_intent,
                runtime=self._turn_tool_context.runtime,
            )
            if current is not None else None
        )

    def abort_current_turn(self, reason: str = "用户中止") -> None:
        """向正在执行的工具广播协作式取消；Task.cancel 仍由 Runtime 负责。"""
        self._turn_abort_signal.cancel(reason)

    def interrupt_current_action(self, reason: str = "用户中断当前 Action") -> None:
        """Interrupt the current Action while preserving the Task for Resume."""
        self._turn_abort_signal.cancel(reason, action_only=True)

    async def _inject_steering(self) -> None:
        """把插话队列里的消息注入历史（每个 step 开始前调用）。

        尾部若是 user 消息则合并（防连续 user——Anthropic 要求角色交替）；
        尾部是 tool/assistant 时作为新 user 消息追加（合法的交替点）。
        """
        await consume_steering_queue(self)

    async def microcompact_tools(
        self,
        *,
        trigger: str = "manual",
    ) -> MicrocompactReport:
        return await self.context_coordinator.microcompact_tools(
            trigger=trigger)

    async def compress_context(
        self,
        force: bool = False,
        *,
        focus: str = "",
        request_tokens: Optional[int] = None,
        output_reserve_tokens: int = 0,
        model_context_window: Optional[int] = None,
        pre_microcompacted: bool = False,
    ) -> bool:
        return await self.context_coordinator.compress_context(
            force=force,
            focus=focus,
            request_tokens=request_tokens,
            output_reserve_tokens=output_reserve_tokens,
            model_context_window=model_context_window,
            pre_microcompacted=pre_microcompacted,
        )

    def _repair_after_cancel(self) -> None:
        self.context_coordinator.repair_after_cancel()

    # -- 内部：一次 LLM 调用 ---------------------------------------------------

    async def _build_llm_request(
        self,
        *,
        step: int,
        prompt_specs: Sequence[object],
        specs: Sequence[ToolSpec],
        tools: Optional[Sequence[ToolSpec]],
    ) -> tuple[List[Message], ContextAssembly, Optional[PreparedLLMRequest]]:
        return await self.context_coordinator.build_llm_request(
            step=step,
            prompt_specs=prompt_specs,
            specs=specs,
            tools=tools,
        )

    def _finalize_context_cache_ledger(
        self, context_snapshot: ContextUsageSnapshot,
    ) -> Optional[ContextCacheLedger]:
        return self.context_coordinator.finalize_context_cache_ledger(
            context_snapshot)

    def _request_snapshot(
        self,
        *,
        step: int,
        specs: Sequence[ToolSpec],
        messages: List[Message],
        context_assembly: ContextAssembly,
        prepared: Optional[PreparedLLMRequest],
    ) -> ContextUsageSnapshot:
        return self.context_coordinator.request_snapshot(
            step=step,
            specs=specs,
            messages=messages,
            context_assembly=context_assembly,
            prepared=prepared,
        )

    async def _llm_turn(self, step: int) -> LLMTurnResult:
        self._apply_model_routing_context(step)
        result = await self.model_executor.run(step)
        route = getattr(self.dependencies.llm, "last_model_route", None)
        if route is not None and hasattr(route, "to_dict"):
            self._observe_gateway_model_route(route)
            await self._flush_routing_persistence()
        return result

    def _observe_gateway_model_route(self, route: object) -> None:
        if not hasattr(route, "to_dict"):
            return
        route_mapping = cast(Mapping[str, object], route.to_dict())
        step_id = str(route_mapping.get("step_id") or "")
        decision_id = str(
            route_mapping.get("route_decision_id") or "")
        route_key = f"{step_id}\0{decision_id}"
        if route_key == self._last_gateway_route_decision_id:
            return
        self._last_gateway_route_decision_id = route_key
        selected = ModelRouteSelected(model_route=route_mapping)
        for outcome in self.routing_tracker.observe(selected):
            self._record_step_routing_outcome(outcome)

    def _handle_gateway_model_route(self, route: object) -> None:
        self._observe_gateway_model_route(route)
        try:
            task = asyncio.create_task(
                self._notify_routing_state_changed())
        except RuntimeError:
            return
        self._routing_persist_scheduled = True
        self._routing_persistence_tasks.add(task)
        task.add_done_callback(
            self._routing_persistence_tasks.discard)

    async def _flush_routing_persistence(self) -> None:
        if self._routing_persistence_tasks:
            pending = tuple(self._routing_persistence_tasks)
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        if self._routing_persist_scheduled:
            self._routing_persist_scheduled = False
            return
        await self._notify_routing_state_changed()

    def _apply_model_routing_context(self, step: int) -> None:
        set_context = getattr(self.dependencies.llm, "set_context", None)
        if not callable(set_context):
            return
        set_route_callback = getattr(
            self.dependencies.llm,
            "set_model_route_callback",
            None,
        )
        if callable(set_route_callback):
            set_route_callback(self._handle_gateway_model_route)
        attribution = self.usage_attribution()
        existing = getattr(self.dependencies.llm, "context", None)
        metadata = (
            dict(existing.metadata)
            if isinstance(existing, GatewayContext) else {}
        )
        signals = self.routing_tracker.signals(step)
        step_id = signals.step_id
        call_id = self.current_call_id or f"{self._current_turn_id}:{step_id}"
        metadata.update({
            "step_routing_signals": signals.to_dict(),
            "step_id": step_id,
            "call_id": call_id,
            "context_cache_epoch": self.routing_tracker.cache_epoch,
            "routing_task_family": self.routing_tracker.task_family,
        })
        trace = getattr(self, "observability_trace_context", None)
        set_context(GatewayContext(
            request_id=f"{self._current_turn_id}:{step_id}",
            tenant_id=attribution.tenant_id or "local",
            principal_id=attribution.principal_id or "local",
            budget=(
                existing.budget
                if isinstance(existing, GatewayContext) else (
                    self.application_request.budget
                    if self.application_request is not None else None
                )
            ) or TaskBudget(),
            metadata=metadata,
            session_id=str(
                self._turn_tool_context.runtime.session_id or ""),
            turn_id=self._current_turn_id,
            step_id=step_id,
            task_id=attribution.task_id,
            execution_id=attribution.runtime_execution_id,
            workspace_id=attribution.workspace_id,
            agent_id=attribution.agent_id,
            project_id=attribution.project_id,
            trace_id=str(getattr(trace, "trace_id", "") or ""),
            traceparent=str(getattr(trace, "traceparent", "") or ""),
            trace_state=dict(
                getattr(trace, "trace_state", {}) or {}),
            verified_principal=(
                existing.verified_principal
                if isinstance(existing, GatewayContext) else None
            ),
        ))

    def _current_tool_pool(self) -> TurnToolPool:
        if self._active_tool_pool is None:
            self._active_tool_pool = TurnToolPool(
                self.services.core.registry,
                intent=self._turn_intent,
                runtime=self._turn_tool_context.runtime,
            )
        return self._active_tool_pool

    def current_tool_pool(self) -> TurnToolPool:
        """Public, read-mostly view used by /tools and diagnostics."""
        return self._current_tool_pool()

    def current_task_workflow(self) -> Optional[TaskWorkflowSelection]:
        """Return the workflow selected for the current turn, if any."""
        return self._turn_workflow

    # -- 内部：执行一批工具调用 -------------------------------------------------

    async def _apply_tool_results(
        self,
        tool_calls: List[ToolCall],
        results: List[ToolExecutionResult],
    ) -> Optional[str]:
        try:
            return await self.tool_executor.apply_results(tool_calls, results)
        finally:
            if self._turn_abort_signal.action_only:
                self._turn_abort_signal.reset()

    async def _run_stream_tool(
        self, tool_call: ToolCall,
    ) -> ToolExecutionResult:
        return await self.tool_executor.run_stream_tool(tool_call)

    async def _publish_tool_result(
        self, tool_call: ToolCall, result: ToolExecutionResult,
    ) -> ToolExecutionResult:
        return await self.tool_executor.publish_tool_result(tool_call, result)

    def _redact_tool_block(self, block: ToolResultBlock) -> ToolResultBlock:
        return self.tool_executor._redact_tool_block(block)

    def _persist_large_output(self, tool_call: ToolCall, content: str) -> str:
        return self.tool_executor.persist_large_output(tool_call, content)

    async def _execute_one(
        self, tool_call: ToolCall,
    ) -> ToolExecutionResult:
        return await self.tool_executor.execute_one(tool_call)

    async def run_lifecycle_hook(
        self, trigger: str, variables: dict[str, str],
    ) -> HookResult:
        """执行生命周期 Hook，并统一注入运行时上下文与审计事件。"""
        if self.services.core.hook_port is None:
            return HookResult()
        resolved = dict(variables)
        resolved.setdefault("workspace", str(self.services.core.tool_context.workspace_root))
        try:
            result = await self.services.core.hook_port.run_lifecycle(trigger, resolved)
        except Exception as exc:
            await self._emit(ErrorOccurred(
                f"{type(exc).__name__}: {exc}", f"hook.{trigger}"))
            return HookResult()
        if result.context:
            self.add_runtime_context(result.context, source=trigger)
        if result.matched:
            await self._emit(HookTriggered(
                trigger, True, result.blocked, "", result.reason,
                result.system_message))
        return result

    async def _before_tool_hook(self, tool_call: ToolCall) -> HookResult:
        if self.services.core.hook_port is None:
            return HookResult()
        try:
            result = await self.services.core.hook_port.before_tool(tool_call)
        except Exception as exc:
            await self._emit(ErrorOccurred(
                f"{type(exc).__name__}: {exc}", "hook.pre_tool_use"))
            return HookResult()
        if result.matched:
            await self._emit(HookTriggered(
                "pre_tool_use", True, result.blocked, tool_call.name,
                result.reason, result.system_message))
        return result

    async def _after_tool_hook(
        self, tool_call: ToolCall, result: ToolResult,
    ) -> HookResult:
        if self.services.core.hook_port is None:
            return HookResult()
        try:
            hook_result = await self.services.core.hook_port.after_tool(
                tool_call, result.content, result.is_error)
        except Exception as exc:
            await self._emit(ErrorOccurred(
                f"{type(exc).__name__}: {exc}", "hook.post_tool_use"))
            return HookResult()
        if hook_result.matched:
            await self._emit(HookTriggered(
                "post_tool_use", True, hook_result.blocked, tool_call.name,
                hook_result.reason, hook_result.system_message))
        return hook_result

    def set_llm(self, llm: LLMProvider) -> None:
        """Replace the provider through an explicit runtime-owned mutation."""
        self.llm = llm
