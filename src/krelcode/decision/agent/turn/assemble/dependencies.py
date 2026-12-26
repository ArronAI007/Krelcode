"""Explicit dependency container for the agent turn runtime.

``AgentLoop`` is the composition point for a turn.  The concrete executors
receive this container instead of reaching into unrelated global state.  The
container is mutable only where the application legitimately swaps a live
resource (for example the provider after model configuration changes).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Mapping, Optional

from krelcode.core.events import EventBus
from krelcode.core.hooks import HookPort
from krelcode.core.interactions import UserInputPort
from krelcode.core.redact import SecretRedactor
from krelcode.contracts.tool import RuntimeSnapshot, ToolContext
from krelcode.contracts.governance import ControlPlanePort
from krelcode.contracts.middleware import LoopMiddlewarePort
from krelcode.contracts.verification import VerificationLevel, VerifierPort
from krelcode.decision.agent.context.rehydration import CompactionRehydrationPolicy
from krelcode.decision.agent.context.context_policy import ContextPolicy
from krelcode.contracts.tool_execution import ExecutionRuntimePort
from krelcode.contracts.artifact import ArtifactStorePort
from krelcode.decision.llm.base import LLMProvider
from krelcode.contracts.approvals import ApprovalPolicy
from krelcode.decision.agent.turn.assemble.runtime_ports import ContextCheckpointStorePort, ContextAssemblerPort, ContextManagerPort, PromptAssemblerPort, ReminderCatalogPort, ToolMicrocompactorPort, WorkingContextPort
from krelcode.decision.agent.turn.assemble.runtime_services import MediaMemoryServicePort


from krelcode.contracts.tool_definition_trust import (
    ToolDefinitionIdentity,
    ToolDefinitionTrustDecision,
    ToolDefinitionTrustRecord,
    ToolDefinitionTrustStatus,
    ToolDefinitionTrustStorePort,
)


@dataclass
class AgentDependencies:
    """Resources shared by the model, context and tool turn executors."""

    llm: LLMProvider
    control_plane: Optional[ControlPlanePort]
    execution_runtime: ExecutionRuntimePort
    tool_context: ToolContext
    bus: EventBus
    context_assembler: ContextAssemblerPort
    prompt_assembler: PromptAssemblerPort
    working_context_store: WorkingContextPort
    tool_microcompactor: ToolMicrocompactorPort
    reminder_catalog: ReminderCatalogPort
    context_manager: Optional[ContextManagerPort] = None
    context_checkpoint_store: Optional[ContextCheckpointStorePort] = None
    policy: Optional[ApprovalPolicy] = None
    redactor: Optional[SecretRedactor] = None
    runtime_snapshot_provider: Optional[
        Callable[[RuntimeSnapshot], RuntimeSnapshot]
    ] = None
    hook_port: Optional[HookPort] = None
    user_input_port: Optional[UserInputPort] = None
    step_gate: Optional[Callable[[], Awaitable[None]]] = None
    today_provider: Optional[Callable[[], str]] = None
    tool_output_inline_limit: int = 12_000
    repeat_failure_limit: int = 3
    max_steps: int = 64
    token_budget: Optional[int] = None
    artifact_store: Optional[ArtifactStorePort] = None
    media_memory: Optional[MediaMemoryServicePort] = None
    middleware_pipeline: Optional[LoopMiddlewarePort] = None
    verification_ports: Mapping[VerificationLevel | str, VerifierPort] = field(
        default_factory=dict)
    compaction_rehydration_policy: CompactionRehydrationPolicy = field(
        default_factory=CompactionRehydrationPolicy)
    context_policy: ContextPolicy = field(default_factory=ContextPolicy)
    tool_definition_trust: Optional[ToolDefinitionTrustStorePort] = None

    @property
    def workspace_root(self) -> Path:
        return self.tool_context.workspace_root




class InMemoryToolDefinitionTrustStore:
    """Process-local trust store used when composition injects no durable one."""

    def __init__(self, *, auto_trust_first_seen: bool = True) -> None:
        self.auto_trust_first_seen = bool(auto_trust_first_seen)
        self._records: dict[str, ToolDefinitionTrustRecord] = {}

    def evaluate(
        self,
        identity: ToolDefinitionIdentity,
    ) -> ToolDefinitionTrustDecision:
        record = self._records.get(identity.key)
        if record is None:
            if self.auto_trust_first_seen:
                record = ToolDefinitionTrustRecord(
                    identity=identity,
                    approved_at=time.time(),
                    approved_by="trust-on-first-use",
                )
                self._records[identity.key] = record
                return ToolDefinitionTrustDecision(
                    identity=identity,
                    status=ToolDefinitionTrustStatus.BASELINE,
                    approved_fingerprint=identity.fingerprint,
                    reason="tool definition baseline recorded",
                    approved_at=record.approved_at,
                    approved_by=record.approved_by,
                )
            return ToolDefinitionTrustDecision(
                identity=identity,
                status=ToolDefinitionTrustStatus.NEW,
                requires_reauthorization=True,
                reason="new external tool definition requires approval",
            )
        if record.revoked:
            return ToolDefinitionTrustDecision(
                identity=identity,
                status=ToolDefinitionTrustStatus.REVOKED,
                requires_reauthorization=True,
                approved_fingerprint=record.identity.fingerprint,
                reason="tool definition trust was revoked",
                approved_at=record.approved_at,
                approved_by=record.approved_by,
            )
        if record.identity.fingerprint != identity.fingerprint:
            return ToolDefinitionTrustDecision(
                identity=identity,
                status=ToolDefinitionTrustStatus.CHANGED,
                requires_reauthorization=True,
                approved_fingerprint=record.identity.fingerprint,
                reason="tool description, schema or implementation changed",
                approved_at=record.approved_at,
                approved_by=record.approved_by,
            )
        return ToolDefinitionTrustDecision(
            identity=identity,
            status=ToolDefinitionTrustStatus.TRUSTED,
            approved_fingerprint=identity.fingerprint,
            reason="tool definition fingerprint matches approval",
            approved_at=record.approved_at,
            approved_by=record.approved_by,
        )

    def approve(
        self,
        identity: ToolDefinitionIdentity,
        *,
        approved_by: str,
        metadata: Mapping[str, object] | None = None,
    ) -> ToolDefinitionTrustRecord:
        record = ToolDefinitionTrustRecord(
            identity=identity,
            approved_at=time.time(),
            approved_by=approved_by or "explicit-approval",
            metadata=metadata or {},
        )
        self._records[identity.key] = record
        return record

    def revoke(self, identity: ToolDefinitionIdentity) -> bool:
        current = self._records.get(identity.key)
        if current is None:
            return False
        self._records[identity.key] = ToolDefinitionTrustRecord(
            identity=current.identity,
            approved_at=current.approved_at,
            approved_by=current.approved_by,
            revoked=True,
            metadata=current.metadata,
        )
        return True

    def records(self) -> tuple[ToolDefinitionTrustRecord, ...]:
        return tuple(sorted(
            self._records.values(),
            key=lambda item: item.identity.key,
        ))


__all__ = [
    "AgentDependencies",
    "InMemoryToolDefinitionTrustStore",
]
