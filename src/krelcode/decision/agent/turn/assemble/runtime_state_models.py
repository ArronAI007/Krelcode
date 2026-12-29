"""Typed state groups and leaf DTOs owned by one ``AgentLoop`` instance.

The loop historically exposed a large number of ad-hoc attributes.  That made
it easy for a command, a subagent or a composition helper to mutate runtime
state without any visible ownership boundary.  This module gives those values
stable names and groups them by concern while keeping the old attribute access
as a compatibility view during the migration.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from itertools import count
from typing import TypedDict
from typing import (
    TYPE_CHECKING,
    Callable,
    Iterator,
    Optional,
    Protocol,
    Sequence,
    cast,
)

from krelcode.core.hooks import HookPort
from .runtime_ports import (
    CompactCheckpointResultPort,
    ContextAssemblerPort,
    ContextManagerPort,
    PromptAssemblerPort,
    ReminderCatalogPort,
    ToolMicrocompactorPort,
    WorkingContextPort,
)
from .runtime_services import (
    AgentDefinitionServicePort,
    RuntimeServiceBinderPort,
    AgentServices,
    BrowserRuntimeServicePort,
    CommandServicePort,
    ExtensionRefresh,
    ExtensionRegistryServicePort,
    LspServicePort,
    MCPServicePort,
    MemoryServicePort,
    OutputStyleServicePort,
    PluginServicePort,
    SessionRecorderPort,
    SkillServicePort,
    TelemetryServicePort,
    WebRuntimeServicePort,
)

if TYPE_CHECKING:
    from krelcode.decision.agent.context.attachments import ContextAttachmentDiff, ContextAttachmentStore
    from krelcode.decision.agent.context.context_cache_ledger import ContextCacheLedger
    from krelcode.decision.agent.context.context_checkpoint_models import ContextRestoreResult, FileIntegrity, WorkspaceFingerprint
    from krelcode.decision.agent.context.context_plan import ContextPlanSnapshot
    from krelcode.decision.agent.context.rehydration import CompactionRehydrationReport
    from krelcode.decision.agent.context.compaction_lifecycle import CompactionQualityReport
    from krelcode.contracts.context_manifest import ContextManifest
    from krelcode.contracts.capability_lock import TaskCapabilityLock
    from krelcode.contracts.runtime_release import RuntimeReleaseManifest
    from krelcode.decision.agent.context.compression import ContextManager
    from krelcode.decision.agent.context.context_checkpoint import ContextCheckpointCoordinator, ContextCheckpointStore
    from krelcode.decision.agent.context.context_source import ContextAssembly
    from krelcode.decision.agent.context.tool_microcompact import MicrocompactReport
    from krelcode.decision.agent.context.workspace import ContextOptions, WorkspaceContext
    from krelcode.decision.agent.context.working_context import WorkingContextStore
    from krelcode.decision.agent.prompt.fragments import PromptFragmentRegistry, PromptSnapshot
    from krelcode.decision.agent.prompt.prompt_models import PromptPlan, ProviderMessages
    from krelcode.decision.agent.prompt.prompt_surface import PromptSurfaceDescriptor, PromptSurfaceRegistry
    from krelcode.decision.agent.prompts import ModelPromptProfile, PromptProfileResolution
    from krelcode.decision.agent.rules import RuleLoader
    from krelcode.decision.agent.turn.assemble.dependencies import AgentDependencies
    from krelcode.decision.agent.turn.assemble.intent import TurnIntent
    from krelcode.decision.agent.turn.assemble.reminders import ReminderSelection
    from krelcode.decision.agent.turn.tool.tool_pool import TurnToolPool
    from krelcode.decision.agent.turn.assemble.workflows import TaskWorkflowSelection
    from krelcode.core.context_usage import ContextUsageSnapshot
    from krelcode.core.events import EventBus
    from krelcode.core.interactions import UserInputPort
    from krelcode.core.messages import Message, SteeringInput
    from krelcode.core.redact import SecretRedactor
    from krelcode.contracts.service_ports import (
        LocalPolicyPort,
        PrincipalPort,
    )
    from krelcode.contracts.application import ApplicationRequest
    from krelcode.contracts.agent import AgentContract
    from krelcode.contracts.loop import Observation
    from ..replay.loop_state import AgentLoopStateMachine
    from .budget import BudgetLedger
    from ..entry.steering_queue import SteeringQueue
    from krelcode.contracts.acceptance import AcceptanceResult
    from krelcode.contracts.tool import RuntimeSnapshot, ToolContext, TurnAbortSignal
    from krelcode.decision.llm.base import LLMProvider
    from krelcode.contracts.safety import ModePermissionContract
    from krelcode.contracts.approvals import ApprovalPolicy


class InstructionLayerPort(Protocol):
    """Structural boundary for subagent instruction layers owned by this state."""

    kind: str
    source: str
    content: str


def _turn_intent() -> "TurnIntent":
    from .intent import TurnIntent

    return TurnIntent()


def _abort_signal() -> "TurnAbortSignal":
    from krelcode.contracts.tool import TurnAbortSignal

    return TurnAbortSignal()


def _steering_queue() -> "SteeringQueue":
    from ..entry.steering_queue import SteeringQueue

    return SteeringQueue()


def _attachment_store() -> "ContextAttachmentStore":
    from krelcode.decision.agent.context.attachments import ContextAttachmentStore

    return ContextAttachmentStore()


def _attachment_diff() -> "ContextAttachmentDiff":
    from krelcode.decision.agent.context.attachments import ContextAttachmentDiff

    return ContextAttachmentDiff(0, 0)


class RunCorrelation(TypedDict):
    """Correlation identity attached to a started run event."""

    session_id: str
    task_id: str
    business_task_id: str
    runtime_execution_id: str
    parent_task_id: str
    call_id: str


@dataclass
class TurnRuntimeState:
    """Per-turn execution state and the current model/tool history."""

    history: list["Message"] = field(default_factory=list)
    runtime_context: list[str] = field(default_factory=list)
    token_total: int = 0
    failure_counts: dict[str, int] = field(default_factory=dict)
    turn_intent: "TurnIntent" = field(default_factory=lambda: _turn_intent())
    turn_workflow: Optional["TaskWorkflowSelection"] = None
    active_tool_pool: Optional["TurnToolPool"] = None
    turn_tool_context: Optional["ToolContext"] = None
    turn_abort_signal: "TurnAbortSignal" = field(
        default_factory=lambda: _abort_signal()
    )
    turn_counter: Iterator[int] = field(default_factory=lambda: count(1))
    direct_counter: Iterator[int] = field(default_factory=lambda: count(1))
    current_turn_id: str = ""
    current_call_id: str = ""
    current_task_id: str = ""
    current_idempotency_key: str = ""
    current_business_task_id: str = ""
    current_runtime_execution_id: str = ""
    current_parent_task_id: str = ""
    current_priority: str = "normal"
    current_scheduling_class: str = "normal"
    current_action_id: str = ""
    input_counter: Iterator[int] = field(default_factory=lambda: count(1))
    turn_prepared: bool = False
    turn_reminder_selection: Optional["ReminderSelection"] = None
    turn_requested_reminder_ids: tuple[str, ...] = ()
    last_reminder_selection: Optional["ReminderSelection"] = None
    application_request: Optional["ApplicationRequest"] = None
    agent_contract: Optional["AgentContract"] = None
    acceptance_result: Optional["AcceptanceResult"] = None
    loop_state: Optional["AgentLoopStateMachine"] = None
    last_observation: Optional["Observation"] = None
    observations: list["Observation"] = field(default_factory=list)
    extension_metadata: dict[str, object] = field(default_factory=dict)
    middleware_evaluations: list[dict[str, object]] = field(
        default_factory=list)
    budget_ledger: Optional["BudgetLedger"] = None
    steering_queue: "SteeringQueue" = field(
        default_factory=lambda: _steering_queue())

    def run_correlation(self, session_id: str) -> RunCorrelation:
        return RunCorrelation(
            session_id=str(session_id or ""),
            task_id=self.current_task_id,
            business_task_id=self.current_business_task_id,
            runtime_execution_id=self.current_runtime_execution_id,
            parent_task_id=self.current_parent_task_id,
            call_id=self.current_call_id,
        )


@dataclass
class ContextRuntimeState:
    """Context, prompt-request observability and checkpoint state."""

    pending_context_refresh: bool = False
    workspace_context: Optional["WorkspaceContext"] = None
    context_options: Optional["ContextOptions"] = None
    context_engine: str = "v3"
    context_enabled: bool = True
    context_integrity: Optional["FileIntegrity"] = None
    last_compact_checkpoint: Optional[CompactCheckpointResultPort] = None
    last_compaction_rehydration: Optional[
        "CompactionRehydrationReport"] = None
    last_compaction_quality: Optional["CompactionQualityReport"] = None
    last_context_restore: Optional["ContextRestoreResult"] = None
    last_context_plan: Optional["ContextPlanSnapshot"] = None
    last_context_manifest: Optional["ContextManifest"] = None
    runtime_release: Optional["RuntimeReleaseManifest"] = None
    task_capability_lock: Optional["TaskCapabilityLock"] = None
    last_context_snapshot: Optional["ContextUsageSnapshot"] = None
    last_context_assembly: Optional["ContextAssembly"] = None
    last_context_cache_ledger: Optional["ContextCacheLedger"] = None
    previous_context_snapshot: Optional["ContextUsageSnapshot"] = None
    previous_context_cache_ledger: Optional["ContextCacheLedger"] = None
    last_mode_permission_contract: Optional["ModePermissionContract"] = None
    context_attachments: "ContextAttachmentStore" = field(
        default_factory=lambda: _attachment_store()
    )
    last_attachment_diff: "ContextAttachmentDiff" = field(
        default_factory=lambda: _attachment_diff()
    )
    last_microcompact_report: Optional["MicrocompactReport"] = None
    context_workspace_fingerprint: Optional["WorkspaceFingerprint"] = None
    restored_workspace_fingerprint: Optional["WorkspaceFingerprint"] = None
    restored_context_checkpoint_id: str = ""
    restored_memory_context: tuple[str, ...] = ()
    restored_relevant_memory_ids: tuple[str, ...] = ()


@dataclass
class PromptRuntimeState:
    """Prompt registry/profile and provider-message observability."""

    prompt_snapshot: Optional["PromptSnapshot"] = None
    prompt_profile: Optional["ModelPromptProfile"] = None
    prompt_profile_resolution: Optional["PromptProfileResolution"] = None
    prompt_profile_name: str = ""
    prompt_profile_config: str = "auto"
    prompt_authoring_enabled: bool = False
    auxiliary_prompt_surfaces: tuple["PromptSurfaceDescriptor", ...] = ()
    last_prompt_plan: Optional["PromptPlan"] = None
    last_provider_messages: Optional["ProviderMessages"] = None
    cache_ledger_owner: str = "main"
    parent_policy_instruction_hash: str = ""
    skill_base_prompt: str = ""
    inherited_memory_ids: tuple[str, ...] = ()
    parent_history_inherited: bool = False
    subagent_definition_name: str = ""
    subagent_instruction_layers: tuple[InstructionLayerPort, ...] = ()


@dataclass
class ExtensionRuntimeState:
    """Reserved compatibility group; extension services are typed services."""


@dataclass
class SessionRuntimeState:
    """Session-scoped mutable state reserved for future use."""


@dataclass
class AgentRuntimeState:
    """Grouped mutable state owned by an ``AgentLoop``."""

    turn: TurnRuntimeState = field(default_factory=TurnRuntimeState)
    context: ContextRuntimeState = field(default_factory=ContextRuntimeState)
    prompt: PromptRuntimeState = field(default_factory=PromptRuntimeState)
    extensions: ExtensionRuntimeState = field(default_factory=ExtensionRuntimeState)
    session: SessionRuntimeState = field(default_factory=SessionRuntimeState)


__all__ = [
    "AgentRuntimeState",
    "ContextRuntimeState",
    "ExtensionRuntimeState",
    "PromptRuntimeState",
    "SessionRuntimeState",
    "TurnRuntimeState",
]
