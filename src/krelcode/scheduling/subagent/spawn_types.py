"""Data passed between subagent spawn stages."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from krelcode.contracts.agent import AgentContract
from krelcode.contracts.agent_authority import AuthorityEnvelope
from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.delegation import DelegationContract, DelegationKind, DelegationParentContext, DelegationRelation, HandoffContract
from krelcode.contracts.identity import RuntimeSandboxBinding
from krelcode.contracts.tool import PermissionMode, Tool, ToolContext
from krelcode.decision.llm.base import LLMProvider
from .definition import AgentDefinition
from .manager_reads import MemoryEntryPort


@dataclass(frozen=True)
class SpawnPreparation:
    parent_context: DelegationParentContext
    origin_task_id: str
    application_request: ApplicationRequest
    contract: DelegationContract
    definition_name: str
    definition_obj: Optional[AgentDefinition]
    isolated: bool
    fork_context: bool
    child_llm: LLMProvider


@dataclass(frozen=True)
class SpawnScope:
    tools: list[Tool]
    memory_entries: tuple[MemoryEntryPort, ...]
    memory_ids: tuple[str, ...]
    selected_mcp: Optional[set[str]]
    permission_mode: PermissionMode
    mcp_servers: tuple[str, ...]
    requested_tool_allowlist: Optional[frozenset[str]]
    effective_contract: DelegationContract
    application_request: ApplicationRequest
    runtime: object
    tool_context: ToolContext
    worktree_path: Optional[Path]
    branch: Optional[str]
    sandbox_binding: RuntimeSandboxBinding


@dataclass(frozen=True)
class SpawnAuthorization:
    authority: AuthorityEnvelope
    agent_contract: AgentContract
    relation_kind: DelegationKind
    responsibility_owner: str
    delegation_relation: DelegationRelation
    handoff_contract: Optional[HandoffContract]


__all__ = ["SpawnAuthorization", "SpawnPreparation", "SpawnScope"]
