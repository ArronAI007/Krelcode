"""Staged preparation of a subagent runtime."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Iterable, List, Optional

from krelcode.decision.agent.prompt.fragments import PromptFragment
from krelcode.decision.agent.prompt.prompt_release import ModelProfileCalibration
from krelcode.decision.agent.prompts import PROMPT_PROFILE_AUTO
from krelcode.decision.agent.turn.tool.tool_pool import normalize_tool_allowlist
from krelcode.contracts.agent import AgentContractFactory
from krelcode.contracts.application import ApplicationRequest, ApplicationRequestFactory, TaskShape
from krelcode.contracts.delegation import DelegationContract, DelegationKind, DelegationParentContext, DelegationRelation, HandoffContract
from krelcode.contracts.delegation_verification import issue_delegation_grant, verify_delegation_contract
from krelcode.contracts.identity import HarnessReleaseIdentity, RuntimeIdentity, RuntimeSandboxBinding
from krelcode.contracts.isolation import TaskCapabilityGrant
from krelcode.contracts.tool import PermissionMode, RunMode, Tool, ToolContext, TurnAbortSignal
from krelcode.core.hooks import HookPort
from krelcode.decision.llm.base import LLMProvider
from krelcode.execution.safety.contract import narrow_permission_mode
from krelcode.contracts.approvals import ApprovalPolicy
from .builtin_agents import DEFAULT_BUILTIN_SUBAGENT_NAME
from .authority import (
    build_subagent_authority,
    child_capability_grant as child_capability_grant_for,
    parent_authority_envelope,
    paths_overlap,
)
from .definition import AgentDefinition, AgentDefinitionManager
from .delegation_runtime import build_delegation_contract, prepare_delegation_runtime
from .limits import AgentQuota, agent_quota_for, cap_application_budget
from .manager_reads import MemoryEntryPort
from .models import AgentHandle
from .sidechain import SidechainStore
from .spawn_runtime import SubagentSpawnRuntimeMixin
from .spawn_types import (
    SpawnAuthorization,
    SpawnPreparation,
    SpawnScope,
)
from .tool_scope import mcp_server_name, restrict_mcp_tools, restrict_memory_tools
from .worktrees import SubagentWorktreeManager
from .workspace_version import capture_workspace_version


class SubagentSpawnMixin(SubagentSpawnRuntimeMixin):
    """Host methods used by the staged spawn workflow."""

    llm: LLMProvider
    llm_resolver: Optional[Callable[[str], LLMProvider]]
    definitions: AgentDefinitionManager
    sidechains: SidechainStore
    worktrees: SubagentWorktreeManager
    tool_context: ToolContext
    redactor: Optional[Any]
    tool_factory: Callable[[], List[Tool]]
    mcp_servers_provider: Optional[Callable[[], Any]]
    _handles: dict[str, AgentHandle]
    hook_port: Optional[HookPort]
    prompt_profile: str = PROMPT_PROFILE_AUTO
    prompt_release_id: str = ""
    prompt_calibrations: tuple[ModelProfileCalibration, ...] = ()
    base_prompt_provider: Optional[Callable[[], str]] = None
    base_prompt_for_llm: Optional[Callable[[LLMProvider], str]] = None
    system_prompt_provider: Optional[Callable[[], str]] = None
    catalog_fragments_provider: Optional[
        Callable[[], Iterable[PromptFragment]]
    ] = None
    max_steps: int = 0
    context_budget: Optional[int] = None
    policy: Optional[ApprovalPolicy] = None
    memory_store: Any = None
    cache_ledger_provider: Optional[Callable[[], Any]] = None
    delegation_grants: Any
    feed_max_entries: int
    feed_max_entry_chars: int
    checkpoint_request: Optional[Callable[..., object]] = None
    default_agent_quota: AgentQuota
    agent_quotas: dict[str, AgentQuota]

    def _relevant_memory(self, task: str) -> tuple[MemoryEntryPort, ...]:
        raise NotImplementedError

    def is_running(self, handle: AgentHandle) -> bool:
        raise NotImplementedError

    async def _prepare_spawn(
        self,
        task: str,
        isolated: Optional[bool],
        fork_context: Optional[bool],
        definition: Optional[str],
        application_request: Optional[ApplicationRequest],
        contract: Optional[DelegationContract],
        parent_context: Optional[DelegationParentContext],
        origin_task_id: str,
    ) -> SpawnPreparation:
        parent_context = parent_context or (
            contract.parent if contract is not None
            else DelegationParentContext(
                parent_session_id=(
                    self.tool_context.runtime.session_id or ""),
                owner="parent",
            )
        )
        origin_task_id = str(
            origin_task_id or parent_context.parent_task_id or "").strip()
        if not parent_context.workspace_version.available:
            parent_context = replace(
                parent_context,
                workspace_version=capture_workspace_version(
                    self.tool_context.workspace_root),
            )
        application_request = application_request or (
            ApplicationRequestFactory.from_input_source(
                "subagent",
                goal=task or "[subagent task]",
                task_shape=TaskShape.MULTI_AGENT,
            )
        )
        if contract is None:
            quota = agent_quota_for(
                str(definition or "").strip()
                or DEFAULT_BUILTIN_SUBAGENT_NAME,
                self.agent_quotas,
                self.default_agent_quota,
            )
            application_request = cap_application_budget(
                application_request, quota)
        contract = contract or build_delegation_contract(
            task=task,
            parent=parent_context,
            application_request=application_request,
        )
        if not contract.parent.workspace_version.available:
            contract = replace(
                contract,
                parent=parent_context,
                contract_hash="",
                delegation_id="",
            )
        if self.sidechains.redactor is None and self.redactor is not None:
            self.sidechains.redactor = self.redactor
        await self.worktrees.ensure_workspace_ready()
        definition_name = (
            str(definition or contract.capabilities.definition).strip()
            or DEFAULT_BUILTIN_SUBAGENT_NAME
        )
        try:
            definition_obj: Optional[AgentDefinition] = self.definitions.get(
                definition_name)
        except KeyError as exc:
            raise ValueError(str(exc)) from exc
        if isolated is None:
            isolated = (
                definition_obj.default_isolated
                if definition_obj else False)
        if fork_context is None:
            fork_context = (
                definition_obj.default_fork_context
                if definition_obj else False)
        child_llm = self.llm
        requested_model = (
            contract.capabilities.model
            or (definition_obj.model if definition_obj is not None else "")
        )
        if requested_model:
            if self.llm_resolver is None:
                raise ValueError(
                    f"DelegationCapabilities 配置了独立 model {requested_model!r}，"
                    "但当前运行环境没有 provider resolver")
            child_llm = self.llm_resolver(requested_model)
        return SpawnPreparation(
            parent_context=parent_context,
            origin_task_id=origin_task_id,
            application_request=application_request,
            contract=contract,
            definition_name=definition_name,
            definition_obj=definition_obj,
            isolated=bool(isolated),
            fork_context=bool(fork_context),
            child_llm=child_llm,
        )

    async def _prepare_spawn_scope(
        self,
        task: str,
        preparation: SpawnPreparation,
        agent_id: str,
    ) -> SpawnScope:
        contract = preparation.contract
        definition_obj = preparation.definition_obj
        tools = list(self.tool_factory())
        selected_mcp: Optional[set[str]] = None
        requested_mcp_servers = (
            contract.capabilities.mcp_servers
            if contract.capabilities.mcp_servers
            else (
                definition_obj.mcp_servers
                if definition_obj is not None else None
            )
        )
        if requested_mcp_servers is not None:
            available_mcp = set(
                self.mcp_servers_provider()
                if self.mcp_servers_provider is not None else ())
            available_mcp.update(
                item for item in (
                    mcp_server_name(tool) for tool in tools) if item)
            requested = set(requested_mcp_servers)
            if "*" not in requested:
                missing = sorted(requested - available_mcp)
                if missing:
                    raise ValueError(
                        "DelegationCapabilities 引用了未知 MCP 服务器: "
                        + ", ".join(missing))
                selected_mcp = requested
            elif requested == {"*"}:
                selected_mcp = available_mcp
            if selected_mcp is not None:
                tools = restrict_mcp_tools(tools, selected_mcp)
        memory_entries = self._relevant_memory(task)
        memory_ids = tuple(str(entry.id) for entry in memory_entries)
        tools = restrict_memory_tools(tools, memory_ids)
        if definition_obj is not None and definition_obj.allowed_tools:
            available = {tool.name for tool in tools}
            allowed = normalize_tool_allowlist(definition_obj.allowed_tools)
            missing = sorted(allowed - available)
            if missing:
                raise ValueError(
                    f"Agent Definition {definition_obj.name!r} 引用了未知工具: "
                    + ", ".join(missing))
            tools = [
                tool for tool in tools
                if tool.name in allowed or tool.name == "tool_search"
            ]
        if contract.capabilities.allowed_tools:
            contract_allowed = frozenset(normalize_tool_allowlist(
                contract.capabilities.allowed_tools))
            available = {tool.name for tool in tools}
            missing = sorted(contract_allowed - available)
            if missing:
                raise ValueError(
                    "DelegationCapabilities 引用了当前定义不可用或未知工具: "
                    + ", ".join(missing))
            tools = [
                tool for tool in tools
                if tool.name in contract_allowed or tool.name == "tool_search"
            ]
        parent_runtime = self.tool_context.runtime
        requested_permission = (
            PermissionMode(contract.capabilities.permission_mode)
            if contract.capabilities.permission_mode
            else PermissionMode(definition_obj.permission_mode)
            if definition_obj is not None and definition_obj.permission_mode
            else parent_runtime.permission_mode
        )
        permission_mode = narrow_permission_mode(
            parent_runtime.permission_mode, requested_permission)
        parent_mcp_allowlist = parent_runtime.mcp_allowlist
        if selected_mcp is not None:
            narrowed_mcp_allowlist = frozenset(selected_mcp)
            if parent_mcp_allowlist is not None:
                narrowed_mcp_allowlist &= parent_mcp_allowlist
            effective_mcp_allowlist: Optional[frozenset[str]] = (
                narrowed_mcp_allowlist)
            tools = restrict_mcp_tools(tools, narrowed_mcp_allowlist)
        else:
            effective_mcp_allowlist = parent_mcp_allowlist
        requested_tool_allowlist = (
            frozenset(normalize_tool_allowlist(definition_obj.allowed_tools))
            if definition_obj is not None and definition_obj.allowed_tools
            else parent_runtime.tool_allowlist
        )
        if (
            definition_obj is not None
            and definition_obj.allowed_tools
            and parent_runtime.tool_allowlist is not None
        ):
            assert requested_tool_allowlist is not None
            requested_tool_allowlist = (
                requested_tool_allowlist
                & frozenset(normalize_tool_allowlist(
                    parent_runtime.tool_allowlist)))
        mcp_servers = tuple(sorted(effective_mcp_allowlist or ()))
        effective_contract, application_request = prepare_delegation_runtime(
            contract,
            parent=preparation.parent_context,
            tools=tools,
            mcp_servers=mcp_servers,
            permission_mode=permission_mode.value,
            definition_name=(
                definition_obj.name if definition_obj is not None
                else preparation.definition_name),
            model=str(getattr(preparation.child_llm, "model", "") or ""),
            application_request=preparation.application_request,
        )
        if not preparation.isolated and effective_contract.scope.write_paths:
            for active in self._handles.values():
                if (
                    not self.is_running(active)
                    or active.delegation_contract is None
                ):
                    continue
                if paths_overlap(
                    effective_contract.scope.write_paths,
                    active.delegation_contract.scope.write_paths,
                ):
                    raise ValueError(
                        "非隔离子代理的写入范围与活动子代理重叠: "
                        f"{active.id}；请启用 isolated=true 或缩小 write_paths")
        worktree_path: Optional[Path] = None
        branch: Optional[str] = None
        child_capability_grant: Optional[TaskCapabilityGrant] = (
            child_capability_grant_for(
                parent_grant=parent_runtime.capability_grant,
                definition=definition_obj,
                task_id=parent_runtime.turn_id or f"subagent-{agent_id}",
                tenant_id=str(
                    getattr(self.tool_context.principal, "tenant_id", "")
                    or ""),
            ))
        child_runtime = replace(
            parent_runtime,
            run_mode=RunMode.SUBAGENT,
            turn_id=None,
            session_id=f"subagent-{agent_id}",
            tool_allowlist=requested_tool_allowlist,
            permission_mode=permission_mode,
            alive_mcp_servers=(
                frozenset(effective_mcp_allowlist or ())
                if selected_mcp is not None
                else parent_runtime.alive_mcp_servers
            ),
            mcp_health_known=(
                True if selected_mcp is not None
                else parent_runtime.mcp_health_known
            ),
            mcp_allowlist=effective_mcp_allowlist,
            capability_grant=child_capability_grant,
        )
        tool_context = replace(
            self.tool_context,
            runtime=child_runtime,
            abort=TurnAbortSignal(),
            skill_allowlist=(
                frozenset(effective_contract.capabilities.skills)
                if effective_contract.capabilities.skills else None
            ),
        )
        if preparation.isolated:
            worktree_path, branch = await self.worktrees.create(agent_id)
            parent_sandbox = getattr(self.tool_context, "sandbox", None)
            tool_context = ToolContext(
                workspace_root=worktree_path,
                sandbox=(parent_sandbox.rebind(worktree_path)
                         if parent_sandbox is not None else None),
                sandbox_enabled=parent_sandbox is not None,
                runtime=child_runtime,
                services=self.tool_context.services,
                shell_jobs=getattr(self.tool_context, "shell_jobs", None),
                skill_allowlist=(
                    frozenset(effective_contract.capabilities.skills)
                    if effective_contract.capabilities.skills else None
                ),
            )
        parent_sandbox = getattr(self.tool_context, "sandbox", None)
        sandbox_binding = RuntimeSandboxBinding(
            profile="subagent",
            backend=str(getattr(parent_sandbox, "backend", "static")),
            enabled=self.tool_context.sandbox_enabled,
            network=bool(getattr(parent_sandbox, "network", False)),
            permission_profile=permission_mode.value,
        )
        return SpawnScope(
            tools=tools,
            memory_entries=memory_entries,
            memory_ids=memory_ids,
            selected_mcp=selected_mcp,
            permission_mode=permission_mode,
            mcp_servers=mcp_servers,
            requested_tool_allowlist=requested_tool_allowlist,
            effective_contract=effective_contract,
            application_request=application_request,
            runtime=child_runtime,
            tool_context=tool_context,
            worktree_path=worktree_path,
            branch=branch,
            sandbox_binding=sandbox_binding,
        )

    async def _authorize_spawn_scope(
        self,
        preparation: SpawnPreparation,
        scope: SpawnScope,
        agent_id: str,
    ) -> SpawnAuthorization:
        parent_sandbox = getattr(self.tool_context, "sandbox", None)
        principal = self.tool_context.principal
        authority_tools = (
            [
                tool for tool in scope.tools
                if tool.name in scope.requested_tool_allowlist
            ]
            if scope.requested_tool_allowlist is not None
            else list(scope.tools)
        )
        authority = build_subagent_authority(
            scope.effective_contract,
            tools=authority_tools,
            mcp_servers=scope.mcp_servers,
            network_allowed=bool(getattr(parent_sandbox, "network", False)),
        )
        principal_id = str(getattr(principal, "subject", "") or "local")
        principal_tenant = str(
            getattr(principal, "tenant_id", "") or "local")
        provider = self.mcp_servers_provider
        parent_authority = parent_authority_envelope(
            catalog=self.tool_factory(),
            tool_allowlist=self.tool_context.runtime.tool_allowlist,
            mcp_allowlist=self.tool_context.runtime.mcp_allowlist,
            offered_mcp=tuple(provider()) if callable(provider) else (),
            network_allowed=bool(getattr(parent_sandbox, "network", False)),
        )
        grant = self.delegation_grants.for_contract(
            scope.effective_contract.delegation_id)
        if grant is None:
            grant = self.delegation_grants.put(issue_delegation_grant(
                scope.effective_contract,
                issuer_principal_id=principal_id,
                issuer_tenant_id=principal_tenant,
                subject_principal_id=principal_id,
                subject_tenant_id=principal_tenant,
                audience=preparation.definition_name,
                ttl_seconds=min(
                    3600.0,
                    float(scope.effective_contract.budget.timeout_seconds)
                    if scope.effective_contract.budget.timeout_seconds
                    else 3600.0,
                ),
                authority=authority,
            ))
        verification = verify_delegation_contract(
            scope.effective_contract,
            grant,
            parent_authority=parent_authority,
            requested_authority=authority,
            expected_audience=preparation.definition_name,
        )
        if not verification.valid:
            raise ValueError(
                "DelegationContract 核验失败: "
                + "; ".join(verification.reasons))
        if verification.effective_authority is not None:
            authority = verification.effective_authority
        agent_contract = AgentContractFactory.from_application(
            scope.application_request,
            principal=RuntimeIdentity(
                principal_id=principal_id,
                auth_method=str(
                    getattr(principal, "auth_method", "") or "local"),
            ),
            harness_release=HarnessReleaseIdentity(
                agent_definition_id=(
                    preparation.definition_obj.name
                    if preparation.definition_obj is not None else "")),
            sandbox=scope.sandbox_binding,
            tool_allowlist=tuple(tool.name for tool in scope.tools),
            mcp_allowlist=scope.mcp_servers,
            authority=authority,
            metadata={
                "subagent_id": agent_id,
                "delegation_id": scope.effective_contract.delegation_id,
                "delegation_contract_hash": (
                    scope.effective_contract.contract_hash),
                "parent_task_id": preparation.parent_context.parent_task_id,
                "parent_turn_id": preparation.parent_context.parent_turn_id,
                "parent_session_id": (
                    preparation.parent_context.parent_session_id),
                "relation_kind": DelegationKind(
                    scope.effective_contract.relation_kind).value,
            },
        )
        relation_kind = DelegationKind(scope.effective_contract.relation_kind)
        responsibility_owner = (
            f"subagent:{agent_id}"
            if relation_kind is DelegationKind.HANDOFF
            else preparation.parent_context.owner
        )
        delegation_relation = DelegationRelation(
            delegation_id=scope.effective_contract.delegation_id,
            parent_task_id=preparation.parent_context.parent_task_id,
            parent_turn_id=preparation.parent_context.parent_turn_id,
            parent_session_id=preparation.parent_context.parent_session_id,
            agent_id=agent_id,
            kind=relation_kind,
            from_owner=preparation.parent_context.owner,
            responsibility_owner=responsibility_owner,
            recovery_checkpoint_id=(
                scope.effective_contract.recovery_checkpoint_id),
        )
        handoff_contract = None
        if relation_kind is DelegationKind.HANDOFF:
            handoff_contract = HandoffContract(
                handoff_id="",
                delegation_id=scope.effective_contract.delegation_id,
                from_owner=preparation.parent_context.owner,
                to_owner=f"subagent:{agent_id}",
                recovery_checkpoint_id=(
                    scope.effective_contract.recovery_checkpoint_id),
                state_digest="",
                state=(
                    dict(scope.effective_contract.handoff_state)
                    or scope.effective_contract.known_context.to_dict()
                ),
            )
            checkpoint_request = getattr(
                self, "checkpoint_request", None)
            if callable(checkpoint_request):
                try:
                    checkpoint_request(
                        preparation.parent_context.parent_task_id,
                        "handoff",
                        reason="subagent handoff prepared",
                        metadata={
                            "delegation_id": (
                                scope.effective_contract.delegation_id),
                            "agent_id": agent_id,
                            "relation_kind": relation_kind.value,
                        },
                    )
                except Exception:
                    pass
        return SpawnAuthorization(
            authority=authority,
            agent_contract=agent_contract,
            relation_kind=relation_kind,
            responsibility_owner=responsibility_owner,
            delegation_relation=delegation_relation,
            handoff_contract=handoff_contract,
        )



__all__ = [
    "SpawnAuthorization",
    "SpawnPreparation",
    "SpawnScope",
    "SubagentSpawnMixin",
]
