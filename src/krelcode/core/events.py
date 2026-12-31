"""类型化事件与事件总线（借鉴 DeepSeek Harness 的 typed events）。

UI / 会话持久化 / 审计都是事件总线的旁路订阅者，agent 内核对其零感知。
handler 可以是同步或异步函数；subscribe 返回退订函数。
"""

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field, replace
from typing import (
    Awaitable, Callable, Deque, Dict, List, Mapping, Optional, Tuple, Union,
)

from .event_dispatch import (
    BoundedDispatcher,
    DeliveryFailure,
    DeliveryHealth,
    SubscriberPolicy,
)
from .messages import Message, ToolCall, ToolResultBlock
from .settings import EventDeliverySettings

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
class LLMToolCallStartedDelta(AgentEvent):
    """A tool call is forming in the model stream, before it can execute."""

    index: int
    call_id: str
    name: str

@dataclass(frozen=True)
class LLMToolCallArgumentsDelta(AgentEvent):
    """Raw JSON fragment for a tool call that is still streaming."""

    index: int
    partial_json: str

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
    provider: str = ""
    model: str = ""
    request_messages: Tuple[Message, ...] = ()
    request_tools: Tuple[Mapping[str, object], ...] = ()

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
    agent_id: str = ""
    task_id: str = ""
    task_type: str = ""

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
    full_content: str = ""
    task_id: str = ""
    agent_id: str = ""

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
class SandboxDegraded(AgentEvent):
    """Requested sandbox backend could not be honoured; ``auto`` fell back.

    Content-light by design: only backend names, platform and a bounded reason
    are exposed, never the command line or workspace contents.
    """

    requested_backend: str
    effective_backend: str
    platform: str = ""
    reason: str = ""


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
    # 子代理不进任务运行时，因此不参与恢复；这里显式声明，避免下游误以为可 resume
    resumable: bool = False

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

@dataclass(frozen=True)
class SubscriberFailure:
    """One isolated subscriber failure, kept for diagnostics and assertions."""

    handler: str
    error_type: str
    message: str


class EventBus:
    """按订阅顺序分发不可变事件。

    每个订阅者的**单次投递**都有上界（来自 ``EventDeliverySettings``）：超时或异常
    记为 ``SubscriberFailure`` 并向其余订阅者补发 ``ErrorClassified``；订阅者**永不
    被退订**（退订在生产里不可恢复，等于让它永久闭嘴），同一订阅者同类失败只告警
    一次、计数继续涨。需要尽早暴露 bug 的宿主（例如单元测试）可显式
    ``EventBus(strict=True)`` 让失败继续向上传播。
    """

    def __init__(
        self,
        *,
        strict: bool = False,
        max_failures: int = 64,
        delivery: Optional[EventDeliverySettings] = None,
    ) -> None:
        self._handlers: List[EventHandler] = []
        self._policies: Dict[int, SubscriberPolicy] = {}
        self._strict = bool(strict)
        self._max_failures = max(1, int(max_failures))
        self._failures: Deque[SubscriberFailure] = deque(
            maxlen=self._max_failures)
        self._failure_count = 0
        self._dispatcher = BoundedDispatcher(delivery)

    def subscribe(
        self,
        handler: EventHandler,
        *,
        policy: Optional[SubscriberPolicy] = None,
    ) -> Callable[[], None]:
        """注册 handler，返回退订函数。

        策略可省略（按 ``EventDeliverySettings`` 的默认值），但 ``critical``
        订阅者必须显式声明可超时/可抢占，否则注册期就报错。
        """
        existing = self._policies.get(id(handler))
        if existing is not None:
            return self._unsubscriber(handler)
        resolved = policy or self._dispatcher.policy_for(handler)
        self._dispatcher.validate(resolved, handler)
        self._handlers.append(handler)
        self._policies[id(handler)] = resolved
        self._dispatcher.register(resolved)
        return self._unsubscriber(handler)

    def _unsubscriber(self, handler: EventHandler) -> Callable[[], None]:
        def unsubscribe() -> None:
            try:
                self._handlers.remove(handler)
            except ValueError:
                pass
            policy = self._policies.pop(id(handler), None)
            if policy is not None:
                # 退订后释放名字，允许同一 handler/名称重新注册。
                self._dispatcher.unregister(policy.name)

        return unsubscribe

    @property
    def delivery(self) -> BoundedDispatcher:
        return self._dispatcher

    def delivery_health(self) -> Tuple[DeliveryHealth, ...]:
        return self._dispatcher.healths()

    async def emit(self, event: AgentEvent) -> None:
        """按订阅顺序分发事件；每个订阅者的等待都有上界。"""
        if not event.observed_at:
            event = replace(event, observed_at=time.time())
        if not event.source_timestamp:
            event = replace(
                event,
                source_timestamp=event.observed_at,
            )
        failed: Dict[int, EventHandler] = {}
        notices: List[ErrorClassified] = []
        for handler in list(self._handlers):
            failure = await self._deliver(handler, event)
            if failure is None:
                continue
            if failure.is_warning:
                notices.append(self._slow_notice(failure))
                continue
            if failure.critical:
                # critical 订阅者（recorder/audit）失败必须让本轮 fail-closed：
                # 记录不全的 turn 不能当作成功继续。
                raise failure.error or asyncio.TimeoutError(
                    f"critical 订阅者 {failure.subscriber} 投递失败")
            if self._strict:
                raise failure.error or asyncio.TimeoutError(
                    f"订阅者 {failure.subscriber} 超过投递上界")
            failed[id(handler)] = handler
            if failure.notify:
                notices.append(self._failure_notice(failure, event))
        if not notices:
            return
        # 只通知本轮未失败的订阅者；通知过程中失败的订阅者也一并隔离，
        # 避免"记录失败的事件又触发失败"的递归风暴。
        for notice in notices:
            for handler in list(self._handlers):
                if id(handler) in failed:
                    continue
                failure = await self._deliver(handler, notice)
                if failure is None or failure.is_warning:
                    continue
                failed[id(handler)] = handler
                if self._strict:
                    raise failure.error or asyncio.TimeoutError(
                        f"订阅者 {failure.subscriber} 超过投递上界")

    async def _deliver(
        self,
        handler: EventHandler,
        event: AgentEvent,
    ) -> Optional[DeliveryFailure]:
        policy = self._policies.get(id(handler))
        if policy is None:
            policy = self._dispatcher.policy_for(handler)
        failure = await self._dispatcher.deliver(handler, policy, event)
        if failure is None or failure.is_warning:
            return failure
        self._failure_count += 1
        self._failures.append(SubscriberFailure(
            handler=failure.subscriber,
            error_type=(
                type(failure.error).__name__
                if failure.error is not None else "TimeoutError"),
            message=failure.detail,
        ))
        return failure

    def _failure_notice(
        self,
        failure: DeliveryFailure,
        event: AgentEvent,
    ) -> ErrorClassified:
        return ErrorClassified(
            category="internal",
            code=(
                "subscriber_timeout" if failure.kind == "timeout"
                else "subscriber_failed"),
            message=(
                f"{failure.subscriber} 处理 {type(event).__name__} 失败: "
                f"{failure.detail}"
            )[:500],
            source="event_bus",
            details={
                "event_type": type(event).__name__,
                "failure_kind": failure.kind,
                "failure_count": self._dispatcher.health(
                    failure.subscriber).failure_count,
            },
        )
    def _slow_notice(self, failure: DeliveryFailure) -> ErrorClassified:
        return ErrorClassified(
            category="performance",
            code="subscriber_slow",
            message=(
                f"同步订阅者 {failure.subscriber} 投递耗时 {failure.detail}；"
                "同步 handler 无法被抢占，请改为 async 或 executor='thread'"
            )[:500],
            source="event_bus",
            details={
            "subscriber": failure.subscriber,
            "detail": failure.detail,
        },
        )
    @property
    def handler_count(self) -> int:
        return len(self._handlers)
    @property
    def strict(self) -> bool:
        return self._strict
    @property
    def failure_count(self) -> int:
        return self._failure_count
    @property
    def failures(self) -> Tuple[SubscriberFailure, ...]:
        return tuple(self._failures)
