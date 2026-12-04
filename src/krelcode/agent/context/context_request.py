"""Input contract for one Context Builder invocation."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Mapping, Optional, Tuple

from krelcode.contracts.identity import RuntimeIdentity
from ...contracts.memory_governance import MemoryAccessGrant
from ...contracts.team import TeamContextView
from ...core.messages import Message

if TYPE_CHECKING:
    from ...contracts.agent import AgentContract
    from ...contracts.application import ApplicationRequest
    from ...agent.prompt.fragments import PromptSnapshot
    from ..turn.tool.tool_pool import TurnToolPool
    from ..turn.assemble.workflows import TaskWorkflowSelection
    from .working_context import WorkingContextSnapshot
    from ..turn.assemble.intent import TurnIntent


@dataclass(frozen=True)
class ContextRequest:
    """Everything a context source may inspect for one model request."""

    turn_id: str
    step: int
    history: Tuple[Message, ...]
    workspace_root: Path
    system_prompt: str = ""
    system_provider_meta: Optional[Mapping[str, object]] = None
    prompt_snapshot: Optional["PromptSnapshot"] = None
    tool_pool: Optional["TurnToolPool"] = None
    intent: Optional["TurnIntent"] = None
    task_workflow: Optional["TaskWorkflowSelection"] = None
    runtime_context: Tuple[str, ...] = ()
    working_context: Optional["WorkingContextSnapshot"] = None
    relevant_memory: Tuple[str, ...] = ()
    application_request: Optional["ApplicationRequest"] = None
    agent_contract: Optional["AgentContract"] = None
    principal: RuntimeIdentity = field(default_factory=RuntimeIdentity)
    project_id: str = ""
    session_id: str = ""
    task_id: str = ""
    memory_access: Optional[MemoryAccessGrant] = None
    team_context: Optional["TeamContextView"] = None


def resolve_runtime_identity(value: object) -> RuntimeIdentity:
    if isinstance(value, RuntimeIdentity):
        return value
    return RuntimeIdentity(
        principal_id=str(
            getattr(value, "principal_id", "local") or "local"),
        tenant_id=str(getattr(value, "tenant_id", "") or ""),
        organization_id=str(
            getattr(value, "organization_id", "") or ""),
    )


def resolve_team_context(value: object) -> TeamContextView | None:
    metadata = getattr(value, "metadata", None)
    if not isinstance(metadata, Mapping):
        return None
    raw = metadata.get("team_context_view")
    if not isinstance(raw, Mapping):
        return None
    return TeamContextView.from_dict(raw)


__all__ = [
    "ContextRequest",
    "resolve_runtime_identity",
    "resolve_team_context",
]
