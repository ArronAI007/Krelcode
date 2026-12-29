"""Typed boundaries shared by the agent turn executors.

The ports in this module deliberately describe capabilities rather than the
concrete ``AgentLoop`` implementation.  This keeps the runtime dependency
container and executor hosts structurally typed while preserving the existing
composition root and public import paths.
"""

from __future__ import annotations

from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
)
from dataclasses import dataclass
from typing import cast

from krelcode.contracts.capacity import CapacitySnapshot
from krelcode.contracts.runtime_state import RuntimeTaskState
from krelcode.contracts.waiting import WakeEvent
from krelcode.contracts.application import ApplicationRequest

if TYPE_CHECKING:
    from krelcode.core.context_usage import ContextUsageSnapshot
    from krelcode.core.events import AgentEvent
    from krelcode.core.hooks import HookResult
    from krelcode.core.messages import Message, ToolCall
    from krelcode.core.redact import SecretRedactor
    from krelcode.contracts.application import ApplicationRequest
    from krelcode.contracts.acceptance import AcceptanceResult
    from krelcode.contracts.agent import AgentContract
    from krelcode.contracts.loop import Observation, WaitCondition
    from krelcode.contracts.loop import VerificationGap
    from krelcode.contracts.middleware import (
        LoopMiddlewarePort,
        MiddlewarePipelineResult,
        StatePatch,
    )
    from krelcode.contracts.model_phase import ModelPhaseRecord
    from krelcode.contracts.tool_invocation import ModelToolDispatch
    from krelcode.contracts.tool_execution import ToolExecutionResult
    from krelcode.contracts.tool import (
        DurableToolOperation,
        ToolContext,
        ToolResult,
        TurnAbortSignal,
    )
    from krelcode.contracts.safety import ModePermissionContract
    from krelcode.contracts.approvals import ApprovalPolicy
    from krelcode.decision.agent.context.attachments import ContextAttachmentDiff, ContextAttachmentStore
    from krelcode.decision.agent.context.compression import CompactResult
    from krelcode.decision.agent.context.workspace import WorkspaceContext
    from krelcode.decision.agent.context.context_policy import ContextBudgetPolicy
    from krelcode.decision.agent.context.rehydration import CompactionRehydrationReport
    from krelcode.decision.agent.context.compact_summary import CompactSummary
    from krelcode.decision.agent.context.compaction_lifecycle import CompactionQualityReport
    from krelcode.contracts.context_manifest import ContextManifest
    from krelcode.decision.agent.context.context_cache_ledger import ContextCacheLedger
    from krelcode.decision.agent.context.context_plan import ContextPlanSnapshot
    from krelcode.decision.agent.context.context_source import ContextAssembly, ContextRequest, ContextSource
    from krelcode.decision.agent.prompt.fragments import PromptFragmentRegistry
    from krelcode.decision.agent.prompts import PromptProfileResolution
    from krelcode.decision.agent.turn.assemble.intent import TurnIntent
    from krelcode.decision.agent.turn.assemble.budget import BudgetLedger
    from krelcode.decision.agent.prompt.prompt_models import PromptPlan, ProviderMessages as PromptProviderMessages
    from krelcode.decision.agent.prompt.prompt_assembler import PromptAssemblyRequest
    from krelcode.decision.agent.prompt.prompt_plan import PromptPlanSnapshot
    from krelcode.decision.agent.prompt.fragments import PromptSnapshot
    from krelcode.decision.agent.turn.assemble.reminders import ReminderCatalog, ReminderContext, ReminderSelection
    from krelcode.decision.agent.context.tool_microcompact import MicrocompactReport
    from krelcode.decision.agent.turn.tool.tool_pool import TurnToolPool
    from krelcode.decision.agent.context.working_context import WorkingContextSnapshot, WorkingEntry
    from krelcode.decision.agent.turn.assemble.workflows import TaskWorkflowSelection
    from krelcode.decision.agent.context.compact_summary import CompactSummary


class ContextManagerPort(Protocol):
    """Behavior required from the context budget/compaction manager."""

    max_tokens: int
    high_watermark_tokens: int
    low_watermark_tokens: int
    last_microcompact_report: Optional["MicrocompactReport"]
    last_compact_result: Optional["CompactResult"]

    def over_budget(
        self,
        history: list["Message"],
        *,
        extra_tokens: int = 0,
        output_reserve_tokens: int = 0,
        model_context_window: Optional[int] = None,
        history_tokens: Optional[int] = None,
    ) -> bool: ...

    async def maybe_compress(
        self,
        history: list["Message"],
        force: bool = False,
        *,
        extra_tokens: int = 0,
        output_reserve_tokens: int = 0,
        model_context_window: Optional[int] = None,
        microcompact: bool = True,
        current_turn_id: str = "",
        focus: str = "",
        authoritative_summary: Optional["CompactSummary"] = None,
    ) -> bool: ...


class ContextAssemblerPort(Protocol):
    """Provider-neutral context source registry and assembler."""

    engine: str

    @property
    def budget_policy(self) -> "ContextBudgetPolicy": ...

    @property
    def source_names(self) -> Tuple[str, ...]: ...

    def register(
        self,
        source: "ContextSource",
        *,
        replace: bool = False,
    ) -> None: ...

    async def assemble(self, request: "ContextRequest") -> "ContextAssembly": ...


class PromptAssemblerPort(Protocol):
    """Single assembly entry point used by the model executor."""

    engine: str

    async def assemble(self, request: "PromptAssemblyRequest") -> "PromptPlan": ...

    def provider_messages(
        self,
        plan: "PromptPlan",
        *,
        tools: Optional[Sequence[Mapping[str, object]]] = None,
    ) -> "PromptProviderMessages": ...


class WorkingContextPort(Protocol):
    """Durable facts the turn runtime may project or recover."""

    redactor: Optional[Callable[[str], str]]

    def snapshot(self) -> "WorkingContextSnapshot": ...

    def upsert(
        self,
        kind: str,
        content: object,
        *,
        id: Optional[str] = None,
        source: str = "agent",
        status: str = "active",
        metadata: Optional[Mapping[str, object]] = None,
    ) -> object | None: ...

    def restore_snapshot(
        self,
        raw: Mapping[str, object],
    ) -> "WorkingContextSnapshot": ...

    def clear(self) -> None: ...

    def invalidate_files(
        self,
        paths: Sequence[str],
        *,
        reason: str = "file-changed",
    ) -> int: ...

    def begin_turn(
        self,
        turn_id: str,
        user_input: str,
    ) -> Optional["WorkingEntry"]: ...

    def record_error(
        self,
        content: str,
        *,
        source: str = "agent",
        metadata: Optional[Mapping[str, object]] = None,
    ) -> Optional["WorkingEntry"]: ...

    def rebuild_from_history(
        self,
        history: Sequence["Message"],
        *,
        max_messages: int = 400,
    ) -> "WorkingContextSnapshot": ...

    def record_plan(
        self,
        items: Sequence[str],
        statuses: Sequence[str],
        *,
        active_index: int = -1,
        explanation: str = "",
        turn_id: str = "",
    ) -> Optional["WorkingEntry"]: ...

    def record_tool_result(
        self,
        tool_call: "ToolCall",
        result: "ToolResult",
        *,
        turn_id: str = "",
    ) -> None: ...


class ToolMicrocompactorPort(Protocol):
    """Deterministic first-tier history compaction."""

    def compact(
        self,
        history: list["Message"],
        *,
        trigger: str = "manual",
        current_turn_id: str = "",
    ) -> "MicrocompactReport": ...


def effective_turn_limits(
    request: Optional[ApplicationRequest],
    default_steps: int,
    default_tokens: Optional[int],
) -> tuple[int, Optional[int]]:
    """Apply task-level budget ceilings without mutating loop defaults."""
    if request is None:
        return default_steps, default_tokens
    budget = request.budget
    return (
        budget.max_steps or default_steps,
        budget.max_tokens or default_tokens,
    )


class CompactSummaryResultPort(Protocol):
    """Content-free summary identity exposed by a compact checkpoint."""

    @property
    def goal(self) -> str: ...

    @property
    def files(self) -> Sequence["CompactFileResultPort"]: ...

    @property
    def tests(self) -> Sequence["CompactTestResultPort"]: ...

    @property
    def next_steps(self) -> Sequence[str]: ...

    @property
    def source(self) -> str: ...

    @property
    def digest(self) -> str: ...

    def as_dict(self) -> Mapping[str, object]: ...


class CompactFileResultPort(Protocol):
    @property
    def path(self) -> str: ...


class CompactTestResultPort(Protocol):
    @property
    def status(self) -> str: ...


class ContextRestoreResultPort(Protocol):
    """Marker for checkpoint restore results projected onto turn state."""


class FileIntegrityPort(Protocol):
    """Marker for current file-integrity verification state."""


class WorkspaceFingerprintPort(Protocol):
    """Marker for workspace identity captured by a checkpoint."""


class CompactCheckpointResultPort(Protocol):
    """Checkpoint result needed by the context turn, without adapter imports."""

    @property
    def id(self) -> str: ...

    @property
    def summary(self) -> CompactSummaryResultPort: ...

    @property
    def before_tokens(self) -> int: ...

    @property
    def after_tokens(self) -> int: ...


class ContextCheckpointStorePort(Protocol):
    """Persistence boundary for context/compact checkpoints (merged store)."""

    def load(self, checkpoint_id: str) -> object: ...

    def record_compact(
        self,
        *,
        pre_compact_history: Sequence["Message"],
        summary: "CompactSummary",
        trigger: str,
        before_tokens: int,
        after_tokens: int,
        session_id: str = "",
        turn_id: str = "",
        boundary: Optional[Mapping[str, object]] = None,
        source_savings: Optional[Mapping[str, int]] = None,
        working_context: Optional[Mapping[str, object]] = None,
        rehydration: Optional[Mapping[str, object]] = None,
        quality: Optional[Mapping[str, object]] = None,
        file_hashes: Optional[Sequence[Any]] = None,
        created_at: Optional[float] = None,
    ) -> Optional["CompactCheckpointResultPort"]: ...


class ReminderCatalogPort(Protocol):
    """Turn-scoped reminder selection."""

    def select(
        self,
        context: "ReminderContext",
        *,
        budget_tokens: int = 0,
    ) -> "ReminderSelection": ...


class _EventHostPort(Protocol):
    async def _emit(self, event: "AgentEvent") -> None: ...


class _ToolPoolHostPort(Protocol):
    def _current_tool_pool(self) -> "TurnToolPool": ...


class ContextTurnHostPort(_EventHostPort, _ToolPoolHostPort, Protocol):
    """State and lifecycle operations owned by the context turn coordinator."""

    history: list["Message"]
    runtime_context: list[str]
    _current_turn_id: str
    _token_total: int
    _turn_intent: "TurnIntent"
    _turn_workflow: Optional["TaskWorkflowSelection"]
    _turn_reminder_selection: Optional["ReminderSelection"]
    _turn_requested_reminder_ids: tuple[str, ...]
    _turn_tool_context: "ToolContext"
    _active_tool_pool: Optional["TurnToolPool"]
    application_request: Optional["ApplicationRequest"]
    agent_contract: Optional["AgentContract"]
    last_reminder_selection: Optional["ReminderSelection"]
    last_prompt_plan: Optional["PromptPlan"]
    last_provider_messages: Optional["PromptProviderMessages"]
    last_context_assembly: Optional["ContextAssembly"]
    last_context_snapshot: Optional["ContextUsageSnapshot"]
    previous_context_snapshot: Optional["ContextUsageSnapshot"]
    last_context_plan: Optional["ContextPlanSnapshot"]
    last_context_manifest: Optional["ContextManifest"]
    task_capability_lock: object | None
    last_context_cache_ledger: Optional["ContextCacheLedger"]
    previous_context_cache_ledger: Optional["ContextCacheLedger"]
    cache_ledger_owner: str
    parent_policy_instruction_hash: str
    last_context_restore: Optional[ContextRestoreResultPort]
    context_integrity: Optional[FileIntegrityPort]
    context_workspace_fingerprint: Optional[WorkspaceFingerprintPort]
    restored_workspace_fingerprint: Optional[WorkspaceFingerprintPort]
    restored_context_checkpoint_id: str
    restored_memory_context: tuple[str, ...]
    restored_relevant_memory_ids: tuple[str, ...]
    pending_context_refresh: bool
    prompt_snapshot: Optional["PromptSnapshot"]
    prompt_registry: Optional["PromptFragmentRegistry"]
    skill_base_prompt: str
    context_attachments: "ContextAttachmentStore"
    last_attachment_diff: "ContextAttachmentDiff"
    last_mode_permission_contract: Optional["ModePermissionContract"]
    last_microcompact_report: Optional["MicrocompactReport"]
    last_compact_checkpoint: Optional["CompactCheckpointResultPort"]
    last_compaction_rehydration: Optional["CompactionRehydrationReport"]
    last_compaction_quality: Optional["CompactionQualityReport"]
    workspace_context: Optional["WorkspaceContext"]
    working_context_store: "WorkingContextPort"
    budget_ledger: Optional["BudgetLedger"]

    async def run_lifecycle_hook(
        self,
        trigger: str,
        variables: dict[str, str],
    ) -> "HookResult": ...



class ModelTurnHostPort(_EventHostPort, _ToolPoolHostPort, Protocol):
    """State required to stream one model response."""

    history: list["Message"]
    _token_total: int
    last_provider_messages: Optional["PromptProviderMessages"]

    def _apply_model_routing_context(self, step: int) -> None: ...

    async def record_model_phase(
        self,
        record: "ModelPhaseRecord",
    ) -> None: ...

    async def load_pending_tool_dispatch(
        self,
        step: int,
    ) -> "ModelToolDispatch | None": ...

    async def _record_tool_invocation_result(
        self,
        tool_call: "ToolCall",
        result: "ToolExecutionResult",
    ) -> None: ...


class ToolTurnHostPort(_EventHostPort, _ToolPoolHostPort, Protocol):
    """State and hook boundaries required for tool batch execution."""

    history: list["Message"]
    _current_turn_id: str
    _turn_abort_signal: "TurnAbortSignal"
    current_action_id: str

    @property
    def current_task_id(self) -> str: ...

    @property
    def current_call_id(self) -> str: ...

    @property
    def current_business_task_id(self) -> str: ...

    @property
    def current_runtime_execution_id(self) -> str: ...

    @property
    def current_idempotency_key(self) -> str: ...
    _failure_counts: dict[str, int]
    _input_counter: Iterator[int]
    _turn_tool_context: "ToolContext"
    tool_context: "ToolContext"
    prompt_profile_resolution: Optional["PromptProfileResolution"]
    agent_contract: Optional["AgentContract"]
    application_request: Optional[ApplicationRequest]
    budget_ledger: Optional["BudgetLedger"]
    last_context_manifest: Optional["ContextManifest"]

    async def _before_tool_hook(
        self, tool_call: "ToolCall") -> "HookResult": ...

    async def _after_tool_hook(
        self,
        tool_call: "ToolCall",
        result: "ToolResult",
    ) -> "HookResult": ...

    async def _before_tool_execution(
        self,
        tool_call: "ToolCall",
    ) -> None: ...

    async def _record_observation(
        self,
        observation: "Observation",
    ) -> None: ...

    async def _enter_waiting(
        self,
        condition: "WaitCondition",
    ) -> None: ...

    async def _resume_waiting(self, request_id: str) -> None: ...

    async def _record_durable_tool_operation(
        self,
        tool_call: "ToolCall",
        operation: "DurableToolOperation",
    ) -> None: ...

    async def _record_tool_invocation_result(
        self,
        tool_call: "ToolCall",
        result: "ToolExecutionResult",
    ) -> None: ...


class LoopRunnerHostPort(
    ContextTurnHostPort,
    ModelTurnHostPort,
    ToolTurnHostPort,
    Protocol,
):
    application_request: Optional["ApplicationRequest"]
    agent_contract: Optional["AgentContract"]
    acceptance_result: Optional["AcceptanceResult"]
    budget_ledger: Optional["BudgetLedger"]
    step_gate: Optional[Callable[[], Awaitable[None]]]
    _turn_abort_signal: "TurnAbortSignal"
    _failure_counts: dict[str, int]
    _token_total: int
    middleware_pipeline: Optional["LoopMiddlewarePort"]

    async def _inject_steering(self) -> None: ...

    async def _llm_turn(self, step: int) -> "LLMTurnResultPort": ...

    async def _apply_tool_results(
        self,
        tool_calls: list["ToolCall"],
        results: Sequence["ToolExecutionResult"],
    ) -> Optional[str]: ...

    async def _bind_loop_state_machine(
        self,
        state: object,
    ) -> None: ...

    async def _record_verification_gaps(
        self,
        gaps: tuple["VerificationGap", ...],
        attempt: int,
    ) -> None: ...

    async def _evaluate_acceptance(
        self,
        text: str,
    ) -> Optional["AcceptanceResult"]: ...

    async def _record_turn_error(self, text: str, source: str) -> None: ...

    def _repair_after_cancel(self) -> None: ...

    async def request_user_input(
        self,
        prompt: str,
        options: tuple[str, ...] = (),
        *,
        allow_free_text: bool = True,
    ) -> Optional[str]: ...

    async def _apply_middleware_result(
        self,
        result: "MiddlewarePipelineResult",
    ) -> tuple["StatePatch", ...]: ...


class LLMTurnResultPort(Protocol):
    message: "Message"
    tool_results: Sequence["ToolExecutionResult"]
    finish_reason: Optional[str]
    usage: Mapping[str, int]


__all__ = [
    "CompactCheckpointResultPort",
    "ContextCheckpointStorePort",
    "CompactSummaryResultPort",
    "ContextAssemblerPort",
    "ContextManagerPort",
    "ContextRestoreResultPort",
    "ContextTurnHostPort",
    "FileIntegrityPort",
    "LoopRunnerHostPort",
    "ModelTurnHostPort",
    "PromptAssemblerPort",
    "ReminderCatalogPort",
    "ToolMicrocompactorPort",
    "ToolTurnHostPort",
    "effective_turn_limits",
    "WorkingContextPort",
    "WorkspaceFingerprintPort",
]


class HarnessControlAdapter:
    def __init__(self, host: object) -> None:
        self.host = host

    def steer(self, message: str) -> str:
        steer = getattr(self.host, "steer")
        return str(steer(message))

    async def interrupt(self, reason: str = "") -> bool:
        query = getattr(self.host, "_query", None)
        task_id = str(getattr(query, "task_id", "") or "")
        if not task_id:
            return False
        interrupt = getattr(self.host, "interrupt_current_action")
        return bool(await interrupt(reason, task_id=task_id))


class TaskRuntimeControlAdapter:
    def __init__(self, host: object) -> None:
        self.host = host

    def inspect(self, task_id: str) -> RuntimeTaskState | None:
        inspect = getattr(self.host, "inspect_task", None)
        return inspect(task_id) if callable(inspect) else None

    async def cancel(self, task_id: str) -> bool:
        cancel = getattr(self.host, "cancel_task")
        return bool(await cancel(task_id))


class EnvironmentControlAdapter:
    def __init__(self, host: object) -> None:
        self.host = host

    def active_environment_id(self, task_id: str) -> str:
        lease = getattr(self.host, "_environment_leases", {}).get(task_id)
        if lease is None:
            return ""
        return str(getattr(lease.instance, "instance_id", "") or "")


class CapacityControlAdapter:
    def __init__(self, host: object) -> None:
        self.host = host

    def snapshot(self) -> CapacitySnapshot:
        snapshot = getattr(self.host, "capacity_snapshot")
        return cast(CapacitySnapshot, snapshot())


class WaitControlAdapter:
    def __init__(self, host: object) -> None:
        self.host = host

    async def submit_wake(
        self,
        *,
        task_id: str,
        source: str = "external_message",
        wait_id: str = "",
        resume_token: str = "",
        event_type: str = "",
        payload: Mapping[str, object] | None = None,
    ) -> WakeEvent:
        submit = getattr(self.host, "submit_wait_wake")
        return cast(WakeEvent, await submit(
            task_id=task_id,
            source=source,
            wait_id=wait_id,
            resume_token=resume_token,
            event_type=event_type,
            payload=payload,
        ))


class DrainControlAdapter:
    def __init__(self, host: object) -> None:
        self.host = host

    def begin(self) -> None:
        begin = getattr(self.host, "begin_drain")
        begin()

    async def drain(self, timeout_seconds: float = 30.0) -> Sequence[str]:
        drain = getattr(self.host, "drain")
        return tuple(await drain(timeout_seconds))


@dataclass(frozen=True)
class RuntimeControlPorts:
    harness: HarnessControlAdapter
    task: TaskRuntimeControlAdapter
    environment: EnvironmentControlAdapter
    capacity: CapacityControlAdapter
    wait: WaitControlAdapter
    drain: DrainControlAdapter


def build_runtime_control_ports(host: object) -> RuntimeControlPorts:
    return RuntimeControlPorts(
        harness=HarnessControlAdapter(host),
        task=TaskRuntimeControlAdapter(host),
        environment=EnvironmentControlAdapter(host),
        capacity=CapacityControlAdapter(host),
        wait=WaitControlAdapter(host),
        drain=DrainControlAdapter(host),
    )


__all__ = [
    "CapacityControlAdapter",
    "DrainControlAdapter",
    "EnvironmentControlAdapter",
    "HarnessControlAdapter",
    "RuntimeControlPorts",
    "TaskRuntimeControlAdapter",
    "WaitControlAdapter",
    "build_runtime_control_ports",
]
