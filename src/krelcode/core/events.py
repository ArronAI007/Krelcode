"""类型化事件与事件总线（借鉴 DeepSeek Harness 的 typed events）。

UI / 会话持久化 / 审计都是事件总线的旁路订阅者，agent 内核对其零感知。
handler 可以是同步或异步函数；subscribe 返回退订函数。
"""

from __future__ import annotations

import inspect
import time
from dataclasses import dataclass, field, replace
from typing import (
    Awaitable, Callable, Dict, List, Mapping, Optional, Tuple, Union,
)

from .context_usage import ContextUsageSnapshot
from .messages import Message, ToolCall, ToolResultBlock


# ---------------------------------------------------------------------------
# 事件家族
# ---------------------------------------------------------------------------

@dataclass(frozen=True, kw_only=True)
class AgentEvent:
    """所有事件的基类。"""

    source_timestamp: float = field(default=0.0, compare=False)
    observed_at: float = field(default=0.0, compare=False)
    trace_id: str = field(default="", compare=False)
    span_id: str = field(default="", compare=False)
    parent_span_id: str = field(default="", compare=False)
    traceparent: str = field(default="", compare=False)


@dataclass(frozen=True)
class RunStarted(AgentEvent):
    user_input: str
    turn_id: str = ""
    session_id: str = ""
    task_id: str = field(default="", compare=False)
    business_task_id: str = field(default="", compare=False)
    runtime_execution_id: str = field(default="", compare=False)
    parent_task_id: str = field(default="", compare=False)
    call_id: str = field(default="", compare=False)
    application: Mapping[str, object] = field(default_factory=dict, compare=False)
    agent_contract: Mapping[str, object] = field(
        default_factory=dict, compare=False)
    workflow: Mapping[str, object] = field(
        default_factory=dict, compare=False)
    trace_links: tuple[Mapping[str, object], ...] = field(
        default_factory=tuple, compare=False)


@dataclass(frozen=True)
class StepStarted(AgentEvent):
    step: int  # 从 1 开始


@dataclass(frozen=True)
class TaskStateChanged(AgentEvent):
    """One externally meaningful task lifecycle transition."""

    task_id: str
    state: str
    previous_state: str = ""
    reason: str = ""
    wait_kind: str = ""
    resume_token: str = ""
    checkpoint_id: str = ""
    turn_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ProgressUpdated(AgentEvent):
    """Stable stage and milestone progress for task-oriented consumers."""

    stage: str
    milestone: str = ""
    message: str = ""
    completed: Optional[int] = None
    total: Optional[int] = None
    percent: Optional[float] = None
    step: int = 0
    metadata: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class LLMStreamDelta(AgentEvent):
    text: str


@dataclass(frozen=True)
class LLMThinkingDelta(AgentEvent):
    """reasoning 模型的增量思考文本（仅展示用，不进历史）。"""
    text: str


@dataclass(frozen=True)
class LLMResponseReceived(AgentEvent):
    message: Message
    usage: Dict[str, int] = field(default_factory=dict)
    call_id: str = ""
    attempt_id: str = ""
    task_id: str = ""
    business_task_id: str = ""
    runtime_execution_id: str = ""
    session_id: str = ""
    turn_id: str = ""
    step: int = 0


@dataclass(frozen=True)
class LLMAttemptCompleted(AgentEvent):
    """One physical Gateway model attempt, content-light and traceable."""

    call_id: str
    attempt_id: str
    attempt_index: int
    provider: str
    model: str
    outcome: str
    started_at: float = 0.0
    finished_at: float = 0.0
    ttft_ms: Optional[float] = None
    total_duration_ms: float = 0.0
    requested_model: str = ""
    logical_model: str = ""
    model_version: str = ""
    endpoint_id: str = ""
    route_decision_id: str = ""
    route_tier: str = ""
    switch_reason: str = ""
    usage_source: str = ""
    settlement_status: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    actual_cost_usd: float = 0.0
    error_type: str = ""
    error_kind: str = ""
    recovery_action: str = ""
    termination: str = ""
    committed: bool = False
    execution_uncertain: bool = False
    step_id: str = ""
    first_token_at: float = 0.0
    normal_finished_at: float = 0.0
    price_version: str = ""
    provider_request_id: str = ""
    upstream_http_status: int = 0
    failure_origin: str = ""


@dataclass(frozen=True)
class ModelRouteSelected(AgentEvent):
    """One Gateway route decision observed by the Harness."""

    model_route: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class QueryPhaseChanged(AgentEvent):
    """查询推进层进入了一个新的可观察阶段。

    phase 是稳定机器标识（如 ``model`` / ``tool`` / ``finalizing``）；
    detail 只用于前台状态栏，不参与控制流。
    """

    phase: str
    detail: str = ""


@dataclass(frozen=True)
class LoopPhaseChanged(AgentEvent):
    """One validated transition in the explicit Agent Loop state machine."""

    phase: str
    previous_phase: str
    reason: str = ""
    step: int = 0
    transition: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class MiddlewareEvaluated(AgentEvent):
    """One deterministic extension-pipeline evaluation."""

    lifecycle_point: str
    action: str
    reason: str = ""
    evaluations: Tuple[Mapping[str, object], ...] = ()
    applied_patches: Tuple[Mapping[str, object], ...] = ()


@dataclass(frozen=True)
class RecoveryDecided(AgentEvent):
    """Structured no-progress or failure recovery decision."""

    failure_class: str
    strategy: str
    reason: str
    retryable: bool = False
    requires_replan: bool = False
    requires_user: bool = False
    attempt: int = 0
    evidence: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ObservationRecorded(AgentEvent):
    """Content-light normalized observation from any feedback source."""

    observation: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class BudgetUpdated(AgentEvent):
    """Content-light snapshot of the unified task budget ledger."""

    budget: Mapping[str, object] = field(default_factory=dict)
    pressure: Tuple[Mapping[str, object], ...] = ()


@dataclass(frozen=True)
class BudgetThresholdReached(AgentEvent):
    """A soft or hard budget threshold was crossed."""

    level: str
    dimensions: Tuple[str, ...] = ()
    budget: Mapping[str, object] = field(default_factory=dict)
    pressure: Tuple[Mapping[str, object], ...] = ()


@dataclass(frozen=True)
class UsageUpdated(AgentEvent):
    """Content-light token, cost and resource usage snapshot."""

    usage: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolCallStarted(AgentEvent):
    tool_call: ToolCall


@dataclass(frozen=True)
class ToolProgress(AgentEvent):
    """工具执行中的短状态；不包含大段正文。"""

    tool_call_id: str
    tool_name: str
    message: str
    data: Dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolOutputDelta(AgentEvent):
    """工具输出的增量片段，供前台缓存/按需展开。"""

    tool_call_id: str
    tool_name: str
    text: str
    stream: str = "stdout"


@dataclass(frozen=True)
class ToolCallCompleted(AgentEvent):
    tool_call: ToolCall
    content: str
    is_error: bool
    blocks: tuple[ToolResultBlock, ...] = ()
    data: Dict[str, object] = field(default_factory=dict)
    diagnostics: Dict[str, object] = field(default_factory=dict)
    execution: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ActionStateChanged(AgentEvent):
    """One validated transition in the unified Harness Action lifecycle."""

    action_id: str
    status: str
    capability_id: str = ""
    detail: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class InterruptRequested(AgentEvent):
    """One operator request to interrupt an Action or Task."""

    request_id: str
    scope: str = "action"
    task_id: str = ""
    action_id: str = ""
    reason: str = ""
    operator: str = ""
    force: bool = False


@dataclass(frozen=True)
class InterruptAcknowledged(AgentEvent):
    """The runtime accepted an interrupt request without losing task state."""

    request_id: str
    scope: str = "action"
    task_id: str = ""
    action_id: str = ""
    task_preserved: bool = True


@dataclass(frozen=True)
class ActionInterrupted(AgentEvent):
    """One Action stopped at a cooperative boundary; the Task remains resumable."""

    action_id: str
    tool_call_id: str = ""
    reason: str = ""
    request_id: str = ""
    task_preserved: bool = True


@dataclass(frozen=True)
class HookTriggered(AgentEvent):
    """Hook 已完成一次可观察/可阻断的决策（不暴露完整命令与输出）。"""
    trigger: str
    matched: bool = False
    blocked: bool = False
    tool_name: str = ""
    reason: str = ""
    system_message: str = ""


@dataclass(frozen=True)
class ApprovalRequested(AgentEvent):
    """策略层需要人工审批（UI 订阅后弹确认；非交互场景由策略 fail-closed）。"""
    tool_call: ToolCall
    reason: str
    # Broker/transport 层的一次性关联键；空值时兼容旧订阅者并退回 tool_call.id。
    request_id: str = ""
    approval_request: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ApprovalResolved(AgentEvent):
    """Terminal HITL approval decision with its effective scope."""

    request_id: str
    decision: str
    tool_call_id: str = ""
    tool_name: str = ""
    scope: str = "action"
    approver: str = ""
    reason: str = ""
    grant_id: str = ""
    expires_at: float = 0.0
    revalidation: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class PermissionDenied(AgentEvent):
    tool_call: ToolCall
    reason: str


@dataclass(frozen=True)
class SecurityDecisionRecorded(AgentEvent):
    """Content-free unified security evidence for audit and trace joins."""

    tool_call_id: str
    security: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class SideEffectConfirmationRequired(AgentEvent):
    """An interrupted or unknown side effect must be confirmed before replay."""

    effect_id: str
    task_id: str = ""
    action_id: str = ""
    tool_call_id: str = ""
    kind: str = ""
    resource: str = ""
    status: str = "unknown"
    reason: str = ""
    evidence: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ArtifactLifecycleChanged(AgentEvent):
    """One observable artifact lifecycle transition."""

    artifact_id: str
    status: str
    kind: str = "artifact"
    uri: str = ""
    media_type: str = ""
    version: str = ""
    digest: str = ""
    size: int = 0
    task_id: str = ""
    action_id: str = ""
    summary: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class EnvironmentLifecycleChanged(AgentEvent):
    """One task Environment lifecycle transition.

    The event is content-light: contract hashes and backend identity are
    sufficient to join lifecycle audit records with an Agent trace without
    exposing environment secrets or workspace contents.
    """

    environment_id: str
    action: str
    state: str
    phase: str = "other"
    duration_ms: Optional[float] = None
    task_id: str = ""
    session_id: str = ""
    contract_digest: str = ""
    backend: str = ""
    detail: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class AcceptanceEvaluated(AgentEvent):
    """Final acceptance evidence for the current application request."""

    acceptance: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ContextMicrocompacted(AgentEvent):
    """Old tool results were deterministically summarized/referenced.

    The event carries only accounting metadata; no tool output or working
    context text is exposed to recorder, stream-json or UI subscribers.
    """

    trigger: str = "manual"
    before_tokens: int = 0
    after_tokens: int = 0
    compacted_count: int = 0
    preserved_count: int = 0
    protected_count: int = 0
    summarized_count: int = 0
    referenced_count: int = 0


# Compatibility name used by early Step 89 integrations.
ToolsMicrocompacted = ContextMicrocompacted


@dataclass(frozen=True)
class ContextCompressed(AgentEvent):
    """历史被结构化摘要压缩，并保留可审计的交接元数据。"""
    before_tokens: int
    after_tokens: int
    strategy: str = "structured_summary"
    summary_source: str = "model"
    generation: int = 0
    high_watermark_tokens: int = 0
    low_watermark_tokens: int = 0
    source_savings: Tuple[Tuple[str, int], ...] = ()
    checkpoint_id: str = ""
    summary_attempt: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class CompactionRehydrated(AgentEvent):
    """Content-light report for post-compaction context restoration."""

    trigger: str = "auto"
    generation: int = 0
    report_digest: str = ""
    files: Tuple[str, ...] = ()
    skills: Tuple[str, ...] = ()
    omitted_files: Tuple[Mapping[str, object], ...] = ()
    omitted_skills: Tuple[Mapping[str, object], ...] = ()
    file_tokens: int = 0
    skill_tokens: int = 0
    total_tokens: int = 0


@dataclass(frozen=True)
class CompactionValidated(AgentEvent):
    """Structured quality report for one compacted context."""

    quality: Mapping[str, object]


@dataclass(frozen=True)
class ContextCheckpointCreated(AgentEvent):
    """A full resume/fork context checkpoint was persisted.

    The event carries identifiers, counts and hashes only. Full history,
    Working Context bodies and memory text remain in the workspace-local
    checkpoint store and are never copied into UI or stream-json channels.
    """

    checkpoint_id: str
    session_id: str = ""
    turn_id: str = ""
    phase: str = "end"
    history_hash: str = ""
    file_count: int = 0
    memory_count: int = 0
    compact_checkpoint_id: str = ""
    context_plan_hash: str = ""


@dataclass(frozen=True)
class ContextAssembled(AgentEvent):
    """一次真实模型请求的上下文组装快照。

    快照只包含 token 分项、缓存边界和哈希，不携带 Prompt 正文。
    """
    snapshot: ContextUsageSnapshot
    ledger: Optional[Mapping[str, object]] = None


@dataclass(frozen=True)
class ContextManifestCreated(AgentEvent):
    """One content-light manifest for one final model call."""

    manifest: Mapping[str, object]


@dataclass(frozen=True)
class ContextDropped(AgentEvent):
    """Budget or scope filtering omitted one or more context sources.

    Only stable source identifiers and accounting metadata are exposed. The
    omitted source bodies remain in the workspace-local stores.
    """

    items: Tuple[str, ...] = ()
    reason: str = "budget"


@dataclass(frozen=True)
class MemoryLoaded(AgentEvent):
    """Memory entries injected into one concrete model request.

    Entry identities, scopes and token accounting are content-free. Memory
    bodies stay inside the assembled prompt and are never copied into events.
    """

    entry_ids: Tuple[str, ...] = ()
    scope_counts: Tuple[Tuple[str, int], ...] = ()
    tokens: int = 0
    source: str = "scoped_memory"
    request_hash: str = ""
    principal_id: str = ""
    retrieval_ms: float = 0.0
    status: str = "ok"


@dataclass(frozen=True)
class KnowledgeLoaded(AgentEvent):
    """Content-free identities for knowledge evidence in one request."""

    document_ids: Tuple[str, ...] = ()
    chunk_ids: Tuple[str, ...] = ()
    sources: Tuple[str, ...] = ()
    scope_counts: Tuple[Tuple[str, int], ...] = ()
    tokens: int = 0
    query_digest: str = ""
    query_chars: int = 0
    retrieval_ms: float = 0.0
    status: str = "ok"


@dataclass(frozen=True)
class MemoryCandidateObserved(AgentEvent):
    """Auto Memory produced or refreshed one review candidate."""

    candidate_id: str
    status: str = "pending"
    trigger: str = ""
    confidence: float = 0.0
    conflict_count: int = 0
    digest: str = ""


@dataclass(frozen=True)
class MemoryWritten(AgentEvent):
    """A memory mutation completed; no memory body is included."""

    memory_id: str = ""
    action: str = "added"
    scope: str = ""
    kind: str = ""
    tokens: int = 0
    source: str = "manual"
    candidate_id: str = ""
    previous_memory_id: str = ""
    reason: str = ""
    index_latency_ms: float = 0.0


@dataclass(frozen=True)
class MemoryGovernanceChanged(AgentEvent):
    """A correction, revocation or deletion changed memory availability.

    The event deliberately carries identities and bounded reasons only.  The
    authoritative memory body remains in the scoped memory store.
    """

    memory_id: str
    action: str
    scope: str = ""
    kind: str = ""
    previous_revision: int = 0
    revision: int = 0
    tombstone_ids: Tuple[str, ...] = ()
    affected_ids: Tuple[str, ...] = ()
    reason: str = ""
    policy_version: str = ""
    operator: str = ""
    index_latency_ms: float = 0.0


@dataclass(frozen=True)
class CompactCheckpointCreated(AgentEvent):
    """A pre-compact handoff checkpoint was persisted."""

    checkpoint_id: str
    generation: int = 0
    before_tokens: int = 0
    after_tokens: int = 0
    summary_digest: str = ""
    strategy: str = "structured_summary"
    trigger: str = "manual"
    source_savings: Tuple[Tuple[str, int], ...] = ()


@dataclass(frozen=True)
class UserSteered(AgentEvent):
    """运行中用户插话被注入历史（Step 26 steering）。"""
    text: str


@dataclass(frozen=True)
class DirectiveApplied(AgentEvent):
    """A durable TaskDirective reached a safe point and was committed."""

    directive_id: str
    kind: str = "add_requirement"
    status: str = "applied"
    plan_revision_id: str = ""
    requires_reapproval: bool = False
    evidence: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class PlanUpdated(AgentEvent):
    """执行计划快照；items 与 statuses 一一对应。

    status 为稳定机器值；active_index 指向执行中的节点，未开始或已全部
    完成时为 -1。``plan_control`` 保留节点依赖、角色、验收证据、修订和
    审批状态；旧消费者可继续只读取 items/statuses。
    """

    items: Tuple[str, ...] = ()
    active_index: int = -1
    statuses: Tuple[str, ...] = ()
    explanation: str = ""
    turn_id: str = ""
    plan_control: Mapping[str, object] = field(
        default_factory=dict, compare=False)


@dataclass(frozen=True)
class UserInputRequested(AgentEvent):
    """工具/工作流请求前台补充输入。"""

    request_id: str
    prompt: str
    options: Tuple[str, ...] = ()
    allow_free_text: bool = True


@dataclass(frozen=True)
class UserInputResolved(AgentEvent):
    """请求已结束；不携带答案正文，避免重复进入可视化/持久化通道。"""

    request_id: str
    answered: bool = False


@dataclass(frozen=True)
class ShellJobStarted(AgentEvent):
    """后台 Shell job 已启动；命令正文应已脱敏。"""

    job_id: str
    command: str
    pid: int
    cwd: str = ""


@dataclass(frozen=True)
class ShellJobOutput(AgentEvent):
    """后台 Shell job 的实时输出片段（已脱敏）。"""

    job_id: str
    sequence: int
    text: str


@dataclass(frozen=True)
class ShellJobFinished(AgentEvent):
    """后台 Shell job 到达终态；preview 为输出尾部摘要。"""

    job_id: str
    command: str
    status: str
    exit_code: Optional[int] = None
    preview: str = ""


@dataclass(frozen=True)
class SubagentSpawned(AgentEvent):
    """子代理创建并开始后台执行。"""
    agent_id: str
    task: str
    definition: str = ""
    delegation_id: str = ""
    parent_task_id: str = ""
    parent_turn_id: str = ""
    parent_session_id: str = ""
    parent_tool_call_id: str = ""
    relation_kind: str = "delegation"
    responsibility_owner: str = ""
    contract_hash: str = ""


@dataclass(frozen=True)
class SubagentFeedUpdated(AgentEvent):
    """子代理 feed 新增一条已脱敏的有序事件。"""
    agent_id: str
    sequence: int
    kind: str
    text: str
    data: Dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class SubagentStateChanged(AgentEvent):
    """子代理运行状态变化；terminal 仍由 SubagentFinished 收口。"""
    agent_id: str
    status: str
    reason: str = ""
    delegation_id: str = ""
    responsibility_owner: str = ""


@dataclass(frozen=True)
class SubagentFinished(AgentEvent):
    """子代理一轮或整个运行到达终态：completed / failed / cancelled / killed。"""
    agent_id: str
    status: str
    preview: str
    delegation_id: str = ""
    accepted: bool = False
    responsibility_owner: str = ""


@dataclass(frozen=True)
class RunFinished(AgentEvent):
    final_text: str
    turn_id: str = ""


@dataclass(frozen=True)
class RunCancelled(AgentEvent):
    reason: str = "用户中止"
    turn_id: str = ""


@dataclass(frozen=True)
class RunFailed(AgentEvent):
    reason: str
    termination: str = "failed"
    turn_id: str = ""
    detail: str = ""
    unfinished: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ErrorOccurred(AgentEvent):
    error: str
    context: str = ""


@dataclass(frozen=True)
class ErrorClassified(AgentEvent):
    """Stable external error contract for recovery and escalation."""

    category: str
    code: str
    message: str
    source: str = ""
    retryable: bool = False
    retry_after: float = 0.0
    side_effect_status: str = ""
    requires_user: bool = False
    recovery_options: Tuple[str, ...] = ()
    details: Mapping[str, object] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 事件总线
# ---------------------------------------------------------------------------

EventHandler = Callable[[AgentEvent], Union[None, Awaitable[None]]]


class EventBus:
    def __init__(self) -> None:
        self._handlers: List[EventHandler] = []

    def subscribe(self, handler: EventHandler) -> Callable[[], None]:
        """注册 handler，返回退订函数。"""
        self._handlers.append(handler)

        def unsubscribe() -> None:
            try:
                self._handlers.remove(handler)
            except ValueError:
                pass

        return unsubscribe

    async def emit(self, event: AgentEvent) -> None:
        """按订阅顺序分发事件；handler 抛出的异常向上传播（尽早暴露 bug）。"""
        if not event.observed_at:
            event = replace(event, observed_at=time.time())
        if not event.source_timestamp:
            event = replace(
                event,
                source_timestamp=event.observed_at,
            )
        for handler in list(self._handlers):
            result = handler(event)
            if inspect.isawaitable(result):
                await result

    @property
    def handler_count(self) -> int:
        return len(self._handlers)
