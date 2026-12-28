"""Build the child loop, checkpoints, feed, sidechain and handle."""

from __future__ import annotations

import time
from functools import partial
from typing import Any, Callable, Iterable, List, Optional, cast

from krelcode.decision.agent.context.compression import ContextManager
from krelcode.decision.agent.context.context_checkpoint import ContextCheckpointCoordinator, ContextCheckpointStore
from krelcode.decision.agent.context.working_context import WorkingContextStore
from krelcode.decision.agent.prompt.fragments import PromptFragment, PromptFragmentRegistry, apply_prompt_snapshot
from krelcode.decision.agent.prompt.prompt_release import ModelProfileCalibration
from krelcode.decision.agent.prompts import PROMPT_PROFILE_AUTO, resolve_prompt_profile
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.assemble.runtime_state_models import InstructionLayerPort
from krelcode.contracts.artifact import ArtifactStorePort
from krelcode.contracts.service_ports import PromptFragmentRegistryPort
from krelcode.contracts.tool import Tool, ToolContext
from krelcode.core.events import EventBus
from krelcode.core.hooks import HookPort
from krelcode.core.layout import WorkspaceLayout
from krelcode.decision.llm.base import LLMProvider
from krelcode.contracts.approvals import ApprovalPolicy
from krelcode.execution.tools.registry import ToolRegistry
from .contracts import STATUS_RUNNING
from .control import AgentControl
from .definition import AgentDefinitionManager
from .delegation_runtime import render_delegation_task
from .limits import AgentQuota, agent_quota_for
from .feed import AgentFeed
from .instructions import build_subagent_instructions, inherited_memory_fragment
from .models import AgentHandle, build_subagent_system_prompt
from .sidechain import SidechainStore
from .spawn_types import (
    SpawnAuthorization,
    SpawnPreparation,
    SpawnScope,
)
from .worktrees import SubagentWorktreeManager


class SubagentSpawnRuntimeMixin:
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
    artifact_store: Optional[ArtifactStorePort] = None
    memory_store: Any = None
    cache_ledger_provider: Optional[Callable[[], Any]] = None
    delegation_grants: Any
    feed_max_entries: int
    feed_max_entry_chars: int
    checkpoint_request: Optional[Callable[..., object]] = None
    default_agent_quota: AgentQuota
    agent_quotas: dict[str, AgentQuota]

    async def _on_child_event(self, handle: AgentHandle, event: Any) -> None:
        raise NotImplementedError

    async def _build_spawn_handle(
        self,
        task: str,
        preparation: SpawnPreparation,
        scope: SpawnScope,
        authorization: SpawnAuthorization,
        agent_id: str,
    ) -> tuple[AgentHandle, str]:
        control = AgentControl()
        child_bus = EventBus()
        child_hook_port = self.hook_port
        if child_hook_port is not None and hasattr(child_hook_port, "rebind"):
            child_hook_port = child_hook_port.rebind(
                scope.tool_context.workspace_root)
        prompt_resolution = resolve_prompt_profile(
            preparation.child_llm,
            getattr(preparation.child_llm, "model", ""),
            configured=self.prompt_profile,
            release_id=self.prompt_release_id,
            calibrations=self.prompt_calibrations,
        )
        if self.base_prompt_for_llm is not None:
            base_prompt = self.base_prompt_for_llm(preparation.child_llm)
        else:
            prompt_provider = (
                self.base_prompt_provider or self.system_prompt_provider)
            base_prompt = (
                prompt_provider()
                if prompt_provider is not None
                else build_subagent_system_prompt(
                    profile=self.prompt_profile,
                    provider=preparation.child_llm,
                    model=getattr(preparation.child_llm, "model", ""),
                )
            )
        instruction_bundle = build_subagent_instructions(
            scope.tool_context.workspace_root,
            task,
            base_prompt=base_prompt,
            definition=preparation.definition_obj,
            redactor=self.redactor,
            base_metadata={
                "prompt_profile": prompt_resolution.name,
                "prompt_profile_requested": prompt_resolution.requested,
                "prompt_profile_match": prompt_resolution.matched_by,
                "prompt_provider": prompt_resolution.provider,
                "prompt_model": prompt_resolution.model,
                "base_prompt_hash": prompt_resolution.base_prompt_hash,
                "prompt_release_id": prompt_resolution.release_id,
                "prompt_release_hash": prompt_resolution.release_hash,
                "prompt_profile_hash": prompt_resolution.profile_hash,
                "profile_calibration_id": prompt_resolution.calibration_id,
                "profile_calibration_hash": prompt_resolution.calibration_hash,
                "profile_calibration_status": (
                    prompt_resolution.calibration_status),
                "profile_calibration_reason": (
                    prompt_resolution.calibration_reason),
            },
        )
        prompt_fragments = list(instruction_bundle.fragments())
        if self.catalog_fragments_provider is not None:
            prompt_fragments.extend(self.catalog_fragments_provider())
        memory_fragment = inherited_memory_fragment(scope.memory_entries)
        if memory_fragment is not None:
            prompt_fragments.append(memory_fragment)
        prompt_registry = PromptFragmentRegistry(prompt_fragments)
        prompt_snapshot = prompt_registry.snapshot()
        scope.tool_context.prompt_registry = cast(
            PromptFragmentRegistryPort, prompt_registry)
        own_working_context = WorkingContextStore(
            scope.tool_context.workspace_root,
            redactor=self.redactor.redact if self.redactor is not None else None,
        )
        quota = agent_quota_for(
            preparation.definition_name,
            self.agent_quotas,
            self.default_agent_quota,
        )
        loop = AgentLoop(
            llm=preparation.child_llm,
            registry=ToolRegistry(scope.tools),
            tool_context=scope.tool_context,
            policy=self.policy,
            bus=child_bus,
            max_steps=self.max_steps,
            token_budget=(
                quota.max_tokens_per_task
                if quota.max_tokens_per_task > 0 else None
            ),
            context_manager=(
                ContextManager(
                    preparation.child_llm, max_tokens=self.context_budget)
                if self.context_budget else None),
            redactor=self.redactor,
            hook_port=child_hook_port,
            step_gate=control.wait_if_paused,
            working_context_store=own_working_context,
            artifact_store=self.artifact_store,
        )
        loop.prompt_registry = prompt_registry
        loop.prompt_profile = prompt_resolution.profile
        loop.prompt_profile_resolution = prompt_resolution
        loop.prompt_profile_name = prompt_resolution.name
        loop.subagent_definition_name = (
            preparation.definition_obj.name
            if preparation.definition_obj is not None else "")
        apply_prompt_snapshot(loop, prompt_snapshot)
        effective_task = render_delegation_task(scope.effective_contract)
        loop.subagent_instruction_layers = tuple(
            cast(InstructionLayerPort, layer)
            for layer in instruction_bundle.layers
        )
        loop.inherited_memory_ids = scope.memory_ids
        loop.parent_history_inherited = False
        parent_ledger = (
            self.cache_ledger_provider()
            if self.cache_ledger_provider is not None else None
        )
        parent_policy_hash = str(getattr(
            parent_ledger, "policy_instruction_hash", "") or "")
        loop.cache_ledger_owner = f"subagent:{agent_id}"
        loop.parent_policy_instruction_hash = parent_policy_hash
        context_store_directory = (
            WorkspaceLayout.for_workspace(
                scope.tool_context.workspace_root).context_checkpoints
            / "subagents" / agent_id
        )
        child_context_store = ContextCheckpointStore(
            scope.tool_context.workspace_root,
            redactor=self.redactor,
            directory=context_store_directory,
        )
        loop.context_checkpoint_store = child_context_store
        child_context_coordinator = ContextCheckpointCoordinator(
            loop=loop,
            store=child_context_store,
            memory_store=self.memory_store,
            capture_start=False,
            capture_workspace=False,
        )
        child_context_coordinator.attach(child_bus)
        loop.context_checkpoint_coordinator = child_context_coordinator
        feed = AgentFeed(
            agent_id,
            redactor=self.redactor,
            max_entries=self.feed_max_entries,
            max_entry_chars=self.feed_max_entry_chars,
        )
        sidechain = self.sidechains.create(agent_id, {
            "task": task,
            "origin_task_id": preparation.origin_task_id,
            "definition": (
                preparation.definition_obj.name
                if preparation.definition_obj else ""),
            "definition_source": (
                preparation.definition_obj.source
                if preparation.definition_obj else ""),
            "definition_path": (
                str(preparation.definition_obj.path)
                if preparation.definition_obj
                and preparation.definition_obj.path else ""),
            "allowed_tools": (
                list(preparation.definition_obj.allowed_tools)
                if preparation.definition_obj else []),
            "model": (
                preparation.definition_obj.model
                if preparation.definition_obj else ""),
            "resolved_model": str(
                getattr(preparation.child_llm, "model", "") or ""),
            "provider": str(
                getattr(preparation.child_llm, "name", "") or ""),
            "prompt_profile": prompt_resolution.name,
            "prompt_release_id": prompt_resolution.release_id,
            "prompt_release_hash": prompt_resolution.release_hash,
            "prompt_profile_hash": prompt_resolution.profile_hash,
            "profile_calibration_id": prompt_resolution.calibration_id,
            "profile_calibration_hash": prompt_resolution.calibration_hash,
            "profile_calibration_status": (
                prompt_resolution.calibration_status),
            "permission_mode": scope.permission_mode.value,
            "mcp_servers": list(scope.mcp_servers),
            "isolated": preparation.isolated,
            "fork_context": preparation.fork_context,
            "worktree": (
                str(scope.worktree_path) if scope.worktree_path else ""),
            "branch": scope.branch or "",
            "parent_history_inherited": False,
            "inherited_memory_ids": list(scope.memory_ids),
            "instruction_layers": instruction_bundle.metadata(),
            "parent_policy_instruction_hash": parent_policy_hash,
            "delegation_contract": scope.effective_contract.to_dict(),
            "delegation_relation": (
                authorization.delegation_relation.to_dict()),
            "handoff_contract": (
                authorization.handoff_contract.to_dict()
                if authorization.handoff_contract is not None else {}
            ),
            "application": scope.application_request.to_dict(),
        })
        handle = AgentHandle(
            id=agent_id,
            task=task,
            loop=loop,
            origin_task_id=preparation.origin_task_id,
            started_at=time.time(),
            worktree=scope.worktree_path,
            branch=scope.branch,
            forked=preparation.fork_context,
            definition=(
                preparation.definition_obj.name
                if preparation.definition_obj else ""),
            feed=feed,
            control=control,
            sidechain_path=sidechain.path,
            sidechain=sidechain,
            inherited_memory_ids=scope.memory_ids,
            instruction_layers=tuple(
                layer.kind for layer in instruction_bundle.layers),
            model=str(getattr(preparation.child_llm, "model", "") or ""),
            provider=str(getattr(preparation.child_llm, "name", "") or ""),
            prompt_profile=prompt_resolution.name,
            permission_mode=scope.permission_mode.value,
            mcp_servers=scope.mcp_servers,
            application_request=scope.application_request,
            agent_contract=authorization.agent_contract,
            delegation_contract=scope.effective_contract,
            delegation_relation=authorization.delegation_relation,
            handoff_contract=authorization.handoff_contract,
            responsibility_owner=authorization.responsibility_owner,
            base_workspace_version=(
                preparation.parent_context.workspace_version),
        )
        self._handles[agent_id] = handle
        child_bus.subscribe(partial(self._on_child_event, handle))
        sidechain.append_message("user", effective_task, source="initial_task")
        sidechain.append_state(STATUS_RUNNING, reason="spawn")
        return handle, effective_task


__all__ = ["SubagentSpawnRuntimeMixin"]
