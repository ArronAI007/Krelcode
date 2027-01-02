"""Agent runtime and model hot-switch composition."""
from __future__ import annotations


import argparse
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, cast

from krelcode.decision.agent.context import CONTEXT_ENGINE_V3
from krelcode.decision.agent.context.context_assembler import ContextAssembler
from krelcode.decision.agent.context.compact_scheduler import BackgroundCompactScheduler
from krelcode.decision.agent.context.context_policy import ResourcePressureController
from krelcode.contracts.degradation import ResourcePressurePolicy
from krelcode.decision.agent.context.context_checkpoint import ContextCheckpointCoordinator, ContextCheckpointStore
from krelcode.decision.agent.context.context_source import DirectoryRulesContextSource, default_context_sources
from krelcode.decision.agent.context.working_context import WorkingContextStore
from krelcode.decision.agent.prompt.cyber_risk import cyber_risk_fragment
from krelcode.core.prompt_injection import new_session_canary
from krelcode.decision.agent.prompt.prompt_sentinel import prompt_sentinel_fragment, session_canary_fragment
from krelcode.decision.agent.prompt.fragments import PromptFragmentRegistry, apply_prompt_snapshot, base_fragments, skills_fragment, sync_rule_fragments
from krelcode.decision.agent.prompt.memory_contract import memory_contract_fragment
from krelcode.decision.agent.prompt.prompt_authoring import prompt_authoring_fragment
from krelcode.decision.agent.prompt.prompt_lab_tool import PromptLabTool
from krelcode.decision.agent.prompt.prompt_release_pipeline import PromptReleaseApprovalService, PromptReleasePipeline, PromptReleaseProposalStore
from krelcode.decision.agent.prompt.prompt_surface_catalog import refresh_prompt_surfaces
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.governance.change_pipeline import DefaultAdmissionGate
from krelcode.decision.agent.turn.assemble.runtime_services import BrowserRuntimeServicePort, MCPServicePort, OutputStyleServicePort, PluginServicePort, WebRuntimeServicePort
from krelcode.contracts.service_ports import PrincipalPort
from krelcode.contracts.tool import Tool, ToolDescriptor, ToolSource
from krelcode.decision.local_policy import LocalPolicy
from krelcode.core.errors import ConfigError
from krelcode.execution.safety.tool_definition_trust import ToolDefinitionTrustStore
from krelcode.extensions import ExtensionRegistry, replace_runtime_extensions
from krelcode.state.knowledge import KnowledgeSearchTool, LocalKnowledgeBase, openai_embedding_from_config
from krelcode.decision.llm.base import LLMProvider
from krelcode.output_styles import OutputStyleConfig, OutputStyleManager
from krelcode.execution.safety.approval_execution import Approver
from krelcode.state.session.media_memory import MediaMemoryService
from krelcode.state.session.memory import sync_memory_fragment
from krelcode.state.session.memory_candidate_coordinator import AutoMemoryCoordinator
from krelcode.state.session.memory_dream import MemoryDreamCoordinator, MemoryDreamScheduler, MemoryDreamStore
from krelcode.state.session.restore import refresh_skill_system_prompt
from krelcode.state.storage import LocalArtifactStore, LocalDelegationGrantStore, LocalDerivedViewRuntimeStore, LocalWorkspaceStore
from krelcode.scheduling.subagent.definition import AgentDefinitionManager
from krelcode.scheduling.subagent.manager import SubagentManager
from krelcode.scheduling.subagent.models import build_subagent_system_prompt
from krelcode.scheduling.subagent.action_tools import build_subagent_runtime_tools
from krelcode.execution.tools.registry import ToolRegistry
from krelcode.execution.tools.builtin.external_event import ExternalEventWaitTool
from krelcode.decision.agent.turn.tool.external_events import LocalExternalEventBroker
from krelcode.state.storage.external_event_inbox import LocalExternalEventInbox
from krelcode.interfaces.ui.status_line import StatusLineOptions, StatusLineRenderer

from krelcode.decision.agent.prompt.fragments import PromptFragment
from krelcode.contracts.service_ports import PromptFragmentRegistryPort, PromptReleasePipelinePort
from krelcode.core.interactions import UserInputPort
from krelcode.core.layout import WorkspaceLayout
from krelcode.core.settings import Settings
from krelcode.execution.tools.catalog_profiles import apply_catalog_policy, configured_tool_names
from krelcode.extensions import ExtensionRecord
from krelcode.execution.plugins import PluginRecord
from krelcode.scheduling.subagent.limits import AgentQuota
from krelcode.scheduling.subagent.sidechain import SidechainStore
from .foundation import build_runtime_foundation
from .providers import gateway_quota_of, offline_batch_runner_of
from .gateways import resolve_gateway_mode
from krelcode.decision.llm.cache import JsonBatchJobStore

from .mcp import compose_mcp_config
from .memory import resolve_auto_memory_mode, resolve_auto_memory_thresholds
from .model_switcher import SubagentManagerPort as _SubagentManagerPort
from .services import PersistenceServices, RuntimeServiceBinder, RuntimeServices
from .subagents import build_subagent_llm_resolver
from .tools import default_tools


def _default_log(message: str) -> None:
    print(message)


async def build_loop(
    args: argparse.Namespace,
    config: Dict[str, Any],
    extra_tools: Optional[List[Tool]] = None,
    log: Callable[[str], None] = _default_log,
    approver: Optional[Approver] = None,
    user_input_port: Optional[UserInputPort] = None,
    local_policy: Optional[LocalPolicy] = None,
    principal: Optional[PrincipalPort] = None,
) -> Tuple[AgentLoop, _SubagentManagerPort]:
    """返回 (AgentLoop, SubagentManager)。

    子代理共享 provider/工作区/审批策略，但工具集由 default_tools() 单独构建
    （不含 spawn 系工具 → 防递归），历史与总线各自独立。
    """
    foundation = await build_runtime_foundation(
        args,
        config,
        log=log,
        approver=approver,
        principal=principal,
        local_policy=local_policy,
    )
    workspace_root = foundation.workspace_root
    policy = foundation.local_policy
    layout = WorkspaceLayout.for_workspace(workspace_root)
    artifact_store = LocalArtifactStore(
        layout.artifacts,
        require_scope=policy.enabled,
    )
    workspace_store = LocalWorkspaceStore(
        layout.workspaces)
    bus = foundation.bus
    llm = foundation.llm
    redactor = foundation.redactor
    context_options = foundation.context_options
    rule_loader = foundation.rule_loader
    workspace_context = foundation.workspace_context
    prompt_authoring_enabled = foundation.prompt_authoring_enabled
    prompt_profile_setting = foundation.prompt_profile_setting
    prompt_release_setting = foundation.prompt_release_setting
    prompt_calibrations = foundation.prompt_calibrations
    prompt_profile_resolution = foundation.prompt_profile_resolution
    memory_store = foundation.memory_store
    media_memory = MediaMemoryService(
        artifact_store,
        memory_store,
        workspace_root=workspace_root,
    )
    raw_knowledge_config = config.get("knowledge")
    knowledge_config: Dict[str, Any] = (
        dict(raw_knowledge_config)
        if isinstance(raw_knowledge_config, dict) else {}
    )
    knowledge_enabled = str(
        knowledge_config.get("enabled", True)
    ).strip().lower() not in {"0", "false", "off", "no"}
    derived_view_runtime = LocalDerivedViewRuntimeStore(
        layout.derived_index_runtime)
    knowledge_base = (
        LocalKnowledgeBase(
            workspace_root,
            redactor=redactor,
            embedding_model=openai_embedding_from_config(knowledge_config),
            rrf_rank_constant=int(
                knowledge_config.get("rrf_rank_constant") or 60),
            view_runtime=derived_view_runtime,
        )
        if knowledge_enabled else None
    )
    base_skill_paths = foundation.base_skill_paths
    custom_commands = foundation.custom_commands
    plugin_manager = foundation.plugin_manager
    plugin_tools = foundation.plugin_tools
    skill_manager = foundation.skill_manager
    skill_tools = foundation.skill_tools
    context_manager = foundation.context_manager
    context_budget = foundation.context_budget
    sandbox = foundation.sandbox
    tool_context = foundation.tool_context
    daemon_options = foundation.daemon_options
    daemon_owned = foundation.daemon_owned
    shell_jobs = foundation.shell_jobs
    approval_policy = foundation.approval_policy
    lsp_manager = foundation.lsp_manager
    web_runtime = foundation.web_runtime
    browser_runtime = foundation.browser_runtime
    notebook_options = foundation.notebook_options
    migration_options = foundation.migration_options
    runtime_section = config.get("runtime")
    runtime_options: Dict[str, Any] = (
        dict(runtime_section)
        if isinstance(runtime_section, dict) else {}
    )
    external_event_broker = (
        LocalExternalEventBroker(
            inbox=LocalExternalEventInbox(
                layout.runtime_external_events
            )
        )
        if bool(runtime_options.get("external_events", False))
        else None
    )
    if external_event_broker is not None:
        tool_context = replace(
            tool_context,
            services=replace(
                tool_context.services,
                external_events=external_event_broker,
            ),
        )
    builtin_tools = default_tools(
        memory_store,
        lsp_manager=lsp_manager,
        web_runtime=web_runtime,
        browser_runtime=browser_runtime,
        notebook_options=notebook_options,
        migration_options=migration_options,
        media_memory=media_memory,
        derived_view_runtime=derived_view_runtime,
    )
    if knowledge_base is not None and any(
            stat.documents for stat in knowledge_base.stats()):
        builtin_tools.append(KnowledgeSearchTool(knowledge_base))
    if prompt_authoring_enabled:
        builtin_tools.append(PromptLabTool())
    if external_event_broker is not None:
        builtin_tools.append(ExternalEventWaitTool())

    def child_tool_factory() -> List[Tool]:
        tools = (
            default_tools(
                memory_store,
                lsp_manager=lsp_manager,
                web_runtime=web_runtime,
                browser_runtime=browser_runtime,
                notebook_options=notebook_options,
                migration_options=migration_options,
                media_memory=media_memory,
                derived_view_runtime=derived_view_runtime,
            )
            + skill_tools
            + (
                [KnowledgeSearchTool(knowledge_base)]
                if knowledge_base is not None
                and any(stat.documents for stat in knowledge_base.stats())
                else []
            )
            + list(extra_tools or [])
            + list(plugin_manager.tools)
        )
        if prompt_authoring_enabled:
            tools.append(PromptLabTool())
        # MCP is registered asynchronously after loop construction; resolve it
        # lazily so spawned agents see the current connected server catalogue.
        for name in registry.names():
            descriptor = registry.descriptor(name)
            if descriptor is not None and descriptor.source is ToolSource.MCP:
                tool = registry.get(name)
                if tool is not None:
                    tools.append(tool)
        return tools

    registry = ToolRegistry(builtin_tools)
    for tool in skill_tools:
        registry.register(tool, ToolDescriptor.from_tool(tool, source=ToolSource.SKILL))
    for tool in extra_tools or []:
        try:
            registry.register(
                tool, ToolDescriptor.from_tool(tool, source=ToolSource.PLUGIN)
            )
        except ValueError as exc:
            log(f"[plugins] 工具注册失败，已隔离: {getattr(tool, 'name', '?')}: {exc}")
    for tool in plugin_tools:
        try:
            registry.register(
                tool, ToolDescriptor.from_tool(tool, source=ToolSource.PLUGIN)
            )
        except ValueError as exc:
            log(f"[plugins] 工具注册失败，已隔离: {tool.name}: {exc}")
    agent_definitions = AgentDefinitionManager(
        workspace_root, extra_paths=plugin_manager.agent_paths
    )
    for agent_issue in agent_definitions.issues:
        log(f"[agents] 跳过无效定义: {agent_issue.path}: {agent_issue.message}")

    def subagent_base_prompt(child_llm: LLMProvider) -> str:
        return build_subagent_system_prompt(
            profile=prompt_profile_setting,
            provider=child_llm,
            model=getattr(child_llm, "model", ""),
        )

    def subagent_catalog_fragments() -> Tuple[PromptFragment, ...]:
        fragments: List[PromptFragment] = []
        catalog = skills_fragment(skill_manager.prompt_index())
        if catalog is not None:
            fragments.append(catalog)
        if prompt_authoring_enabled:
            fragments.append(prompt_authoring_fragment())
        return tuple(fragments)

    if daemon_owned:
        from krelcode.scheduling.daemon.client import DaemonSubagentManager

        daemon_manager = DaemonSubagentManager(
            workspace_root,
            config_path=daemon_options.config_path,
            redactor=redactor,
            idle_timeout=daemon_options.idle_timeout,
        )
        daemon_manager.llm = llm
        daemon_manager.prompt_profile = prompt_profile_setting
        daemon_manager.prompt_release_id = prompt_release_setting
        daemon_manager.prompt_calibrations = tuple(prompt_calibrations)
        manager = cast(_SubagentManagerPort, daemon_manager)
    else:
        quota_settings = Settings.from_config(config).gateway.quota
        default_agent_quota = AgentQuota(
            max_concurrent=quota_settings.agent_max_concurrent,
            max_tokens_per_task=quota_settings.agent_max_tokens_per_task,
            max_cost_usd_per_task=(
                quota_settings.agent_max_cost_usd_per_task),
        )
        agent_quotas = {
            name: AgentQuota(
                max_concurrent=(
                    override.max_concurrent
                    if override.max_concurrent is not None
                    else default_agent_quota.max_concurrent),
                max_tokens_per_task=(
                    override.max_tokens_per_task
                    if override.max_tokens_per_task is not None
                    else default_agent_quota.max_tokens_per_task),
                max_cost_usd_per_task=(
                    override.max_cost_usd_per_task
                    if override.max_cost_usd_per_task is not None
                    else default_agent_quota.max_cost_usd_per_task),
            )
            for name, override in quota_settings.agent_limits.items()
        }
        manager = cast(
            _SubagentManagerPort,
            SubagentManager(
                llm=llm,
                default_agent_quota=default_agent_quota,
                agent_quotas=agent_quotas,
                tool_factory=child_tool_factory,
                tool_context=tool_context,
                policy=approval_policy,
                bus=bus,
                redactor=redactor,
                max_steps=args.max_steps,
                context_budget=context_budget,  # 子代理长任务同样受压缩保护
                # Keep the legacy composite view; new assembly splits base (L1) and
                # the skill catalog (L6) into independent source-attributed fragments.
                system_prompt_provider=(
                    lambda: skill_manager.apply_to_prompt(
                        subagent_base_prompt(manager.llm)
                    )
                ),
                base_prompt_for_llm=subagent_base_prompt,
                prompt_profile=prompt_profile_setting,
                prompt_release_id=prompt_release_setting,
                prompt_calibrations=prompt_calibrations,
                catalog_fragments_provider=subagent_catalog_fragments,
                definitions=agent_definitions,
                memory_store=memory_store,
                llm_resolver=build_subagent_llm_resolver(
                    args,
                    config,
                    lambda: manager.llm,
                    redactor,
                    local_policy=policy,
                ),
                mcp_servers_provider=lambda: tuple(
                    compose_mcp_config(config, dict(plugin_manager.mcp_servers))
                ),
                artifact_store=artifact_store,
                delegation_grants=LocalDelegationGrantStore(
                    layout.delegation_grants),
                max_concurrent=max(
                    1, int(runtime_options.get("max_subagents", 8) or 8)),
            ),
        )
    for tool in build_subagent_runtime_tools(manager):
        registry.register(
            tool, ToolDescriptor.from_tool(tool, source=ToolSource.SUBAGENT)
        )
    output_style_config = OutputStyleConfig.from_config(
        config.get("output_styles"),
        workspace=workspace_root,
        cli_paths=getattr(args, "output_style_dir", ()) or (),
        cli_active=getattr(args, "output_style", None),
    )
    if getattr(args, "no_output_styles", False):
        output_style_config = OutputStyleConfig(
            enabled=False,
            active="",
            paths=output_style_config.paths,
            home=output_style_config.home,
        )
    output_style_manager = OutputStyleManager(
        workspace_root, config=output_style_config
    )
    session_canary = new_session_canary()
    prompt_registry = PromptFragmentRegistry(base_fragments(prompt_profile_resolution))
    prompt_registry.register(cyber_risk_fragment())
    prompt_registry.register(prompt_sentinel_fragment())
    prompt_registry.register(session_canary_fragment(session_canary))
    if memory_store is not None:
        prompt_registry.register(memory_contract_fragment())
    if workspace_context is not None:
        sync_rule_fragments(prompt_registry, workspace_context)
    # v3 keeps Memory out of the system Prompt Registry. It is assembled as a
    # separate, untrusted knowledge layer at request time.
    if context_options.engine != CONTEXT_ENGINE_V3:
        memory_fragment = memory_store.fragment()
        if memory_fragment is not None:
            prompt_registry.register(memory_fragment)
    if prompt_authoring_enabled:
        prompt_registry.register(prompt_authoring_fragment())
    output_style_manager.apply_to_registry(prompt_registry)
    prompt_snapshot = prompt_registry.snapshot()
    # prompt_lab is a read-only execution tool and must inspect the same
    # per-agent Registry used by PromptAssembler. ToolContext is copied for
    # every tool call by AgentLoop, so assigning it here propagates naturally.
    tool_context.prompt_registry = cast(PromptFragmentRegistryPort, prompt_registry)
    prompt_release_pipeline: Optional[PromptReleasePipelinePort] = None
    prompt_release_approval_service: Optional[PromptReleaseApprovalService] = None
    if prompt_authoring_enabled:
        release_store = PromptReleaseProposalStore(workspace_root)
        release_pipeline = PromptReleasePipeline(
            lambda: prompt_registry,
            isolation_context=tool_context,
            store=release_store,
        )
        prompt_release_pipeline = cast(PromptReleasePipelinePort, release_pipeline)
        prompt_release_approval_service = PromptReleaseApprovalService(
            release_store, admission_gate=DefaultAdmissionGate())
        tool_context.prompt_release_pipeline = prompt_release_pipeline
    directory_rules_enabled = (
        not args.no_context
        and context_options.include_rules
        and context_options.include_directory_rules
    )
    working_context_store = WorkingContextStore(
        workspace_root, redactor=redactor.redact
    )
    context_checkpoint_store = (
        None
        if args.no_checkpoint
        else ContextCheckpointStore(workspace_root, redactor=redactor)
    )
    context_sources = default_context_sources(
        rule_loader if directory_rules_enabled else None,
        working_context_store=working_context_store,
        engine=context_options.engine,
        memory_store=memory_store,
        knowledge_retriever=knowledge_base,
    )
    context_assembler = ContextAssembler(context_sources, engine=context_options.engine)
    directory_rule_source = next(
        (
            source
            for source in context_sources
            if isinstance(source, DirectoryRulesContextSource)
        ),
        None,
    )
    loop = AgentLoop(
        llm=llm,
        registry=registry,
        tool_context=tool_context,
        policy=approval_policy,
        bus=bus,
        system_prompt=prompt_snapshot.text,
        max_steps=args.max_steps,
        repeat_failure_limit=args.repeat_failure_limit,
        context_manager=context_manager,
        token_budget=args.token_budget,
        context_assembler=context_assembler,
        user_input_port=user_input_port,
        working_context_store=working_context_store,
        context_checkpoint_store=context_checkpoint_store,
        knowledge=knowledge_base,
        artifact_store=artifact_store,
        media_memory=media_memory,
        external_events=external_event_broker,
        default_task_shape=getattr(args, "task_shape", None),
        tool_definition_trust=ToolDefinitionTrustStore(
            layout.tool_definition_trust),
    )
    loop.confidence_gate_config = Settings.from_config(config).confidence_gate
    from krelcode.core.confidence import assess_semantic_node
    loop.confidence_assessor = assess_semantic_node
    loop.session_canary = session_canary
    loop.services.core.gateway_quota = gateway_quota_of(llm)
    loop.services.core.gateway_mode = resolve_gateway_mode(
        Settings.from_config(config).gateway.mode,
        daemon=bool(getattr(args, "daemon_worker", False)),
    )
    try:
        loop.services.core.offline_batch_runner = offline_batch_runner_of(
            llm,
            store=JsonBatchJobStore(layout.offline_batch_jobs),
        )
    except ConfigError:
        loop.services.core.offline_batch_runner = None
    loop.services.core.progress_config = {
        key: getattr(Settings.from_config(config).runtime, key)
        for key in (
            "progress_window", "progress_repeated_error_threshold",
            "progress_no_fact_threshold", "progress_stagnant_plan_threshold",
            "progress_max_replans",
        )
    }
    loop.derived_view_runtime = derived_view_runtime
    loop.services.core.workspace_store = workspace_store
    skill_manager.set_runtime_context(
        available_tools=registry.names(),
        model=str(getattr(llm, "model", "") or ""),
        principal_id=str(getattr(principal, "subject", "") or ""),
        project_id=str(workspace_root),
    )
    if context_manager is not None:
        context_manager.prompt_surface_registry = loop.prompt_surface_registry
    # fork_context 数据源：getter 形式，/resume 重绑定 loop.history 后依然正确
    manager.get_parent_history = lambda: loop.history
    # Subagent instruction inheritance compares rule/policy hashes from the
    # parent's latest real request; history remains intentionally separate.
    manager.cache_ledger_provider = lambda: loop.last_context_cache_ledger
    loop.prompt_release_pipeline = prompt_release_pipeline
    loop.prompt_release_approval_service = prompt_release_approval_service
    loop.skill_manager = skill_manager
    loop.plugin_manager = cast(PluginServicePort, plugin_manager)
    loop.custom_command_manager = custom_commands
    loop.agent_definitions = agent_definitions
    loop.base_skill_paths = tuple(str(path) for path in base_skill_paths)
    loop.prompt_registry = prompt_registry
    loop.prompt_profile = prompt_profile_resolution.profile
    loop.prompt_profile_resolution = prompt_profile_resolution
    loop.prompt_profile_name = prompt_profile_resolution.name
    loop.prompt_profile_config = prompt_profile_setting
    loop.prompt_authoring_enabled = prompt_authoring_enabled
    loop.context_options = context_options
    loop.context_engine = context_options.engine
    loop.context_enabled = not args.no_context
    loop.workspace_context = workspace_context
    loop.rule_loader = rule_loader
    loop.directory_rule_source = directory_rule_source
    loop.lsp_manager = lsp_manager
    loop.output_style_manager = cast(OutputStyleServicePort, output_style_manager)
    loop.web_runtime = cast(WebRuntimeServicePort, web_runtime)
    loop.browser_runtime = cast(BrowserRuntimeServicePort, browser_runtime)
    loop.notebook_options = notebook_options
    loop.migration_options = migration_options
    loop.status_line_renderer = StatusLineRenderer(StatusLineOptions.from_config(config.get('status_line')))
    loop.sync_context_attachments(include_mcp=False)
    context_coordinator = None
    if context_checkpoint_store is not None:
        context_coordinator = ContextCheckpointCoordinator(
            loop=loop,
            store=context_checkpoint_store,
            memory_store=memory_store,
            redactor=redactor,
            log=log,
        )
        context_coordinator.attach(bus)
    typed_settings = Settings.from_config(config)
    if (
        context_manager is not None
        and typed_settings.context.background_compact
    ):
        compact_scheduler = BackgroundCompactScheduler(
            loop.history,
            context_manager,
            history_provider=lambda: loop.history,
            bus=bus,
            trigger_ratio=typed_settings.context.background_compact_ratio,
            ledger_provider=lambda: loop.budget_ledger,
        )
        compact_scheduler.attach(bus)
        loop.compact_scheduler = compact_scheduler
    loop.resource_pressure_controller = ResourcePressureController(
        ResourcePressurePolicy(
            trigger_ratio=min(
                typed_settings.runtime.resource_pressure_ratio,
                typed_settings.context.pressure_trigger_ratio,
            ),
            low_priority_trigger_ratio=min(
                typed_settings.runtime.resource_pressure_ratio, 0.50),
            critical_ratio=(
                typed_settings.runtime.resource_pressure_critical_ratio),
            dynamic_degradation=(
                typed_settings.runtime.dynamic_degradation),
            allow_stale_cache=(
                typed_settings.runtime.stale_cache_fallback),
        ),
    )
    apply_prompt_snapshot(loop, prompt_snapshot)
    from krelcode.review import review_prompt_surface
    from krelcode.decision.security_review.surfaces import security_review_prompt_surface

    loop.auxiliary_prompt_surfaces = (review_prompt_surface(), security_review_prompt_surface())
    refresh_prompt_surfaces(loop)

    suggest_threshold, auto_threshold = resolve_auto_memory_thresholds(args, config)
    auto_memory = AutoMemoryCoordinator(
        loop,
        memory_store,
        mode=resolve_auto_memory_mode(args, config),
        suggest_threshold=suggest_threshold,
        auto_threshold=auto_threshold,
        on_memory_changed=lambda: sync_memory_fragment(loop, memory_store),
        log=log,
    )
    auto_memory.attach(bus)
    loop.auto_memory = auto_memory
    memory_config = config.get("memory") or {}
    if not isinstance(memory_config, dict):
        memory_config = {}
    dream_mode = str(memory_config.get("dream_mode", "suggest")).lower()
    dream_coordinator = MemoryDreamCoordinator(
        memory_store,
        MemoryDreamStore(workspace_root),
    )
    loop.memory_dream = dream_coordinator
    if dream_mode not in {"off", "suggest"}:
        dream_mode = "suggest"
    run_dream = (
        dream_mode == "suggest"
        and resolve_auto_memory_mode(args, config).value != "off"
    )
    memory_settings_for_scheduler = getattr(typed_settings, "memory", None)
    reap_enabled = bool(getattr(
        memory_settings_for_scheduler, "lifecycle_reap_enabled", True))
    health_enabled = bool(getattr(
        memory_settings_for_scheduler, "health_audit_enabled", True))
    health_interval = float(getattr(
        memory_settings_for_scheduler,
        "health_audit_interval_seconds", 60.0) or 60.0)
    if run_dream or reap_enabled or health_enabled:
        try:
            dream_idle_seconds = float(
                memory_config.get("dream_idle_seconds", 30.0))
        except (TypeError, ValueError):
            dream_idle_seconds = 30.0
        dream_scheduler = MemoryDreamScheduler(
            dream_coordinator,
            bus=bus,
            idle_seconds=dream_idle_seconds,
            run_dream=run_dream,
            reap_enabled=reap_enabled,
            health_enabled=health_enabled,
            health_interval_seconds=health_interval,
        )
        loop.memory_dream_scheduler = dream_scheduler
        dream_scheduler.start_startup_drain()

    extension_registry = ExtensionRegistry()
    loop.extension_registry = extension_registry

    def refresh_extensions_basic() -> Tuple[ExtensionRecord, ...]:
        result = replace_runtime_extensions(
            extension_registry,
            plugins=plugin_manager,
            skills=skill_manager,
            agents=agent_definitions,
            tools=registry,
        )
        refresh_prompt_surfaces(loop)
        return result

    refresh_extensions_basic()

    async def reload_plugins() -> Tuple[PluginRecord, ...]:
        old_tool_names = {tool.name for tool in plugin_manager.tools}
        records = await plugin_manager.reload()
        for name in old_tool_names:
            registry.unregister(name)
        for plugin_tool in plugin_manager.tools:
            try:
                registry.register(
                    plugin_tool,
                    ToolDescriptor.from_tool(plugin_tool, source=ToolSource.PLUGIN),
                )
            except ValueError as exc:
                log(f"[plugins] 工具注册失败，已隔离: {plugin_tool.name}: {exc}")
        skill_manager.set_extra_paths(
            [*plugin_manager.skill_paths, *loop.base_skill_paths],
            reload=True,
        )
        agent_definitions.set_extra_paths(plugin_manager.agent_paths, reload=True)
        refresh_skill_system_prompt(loop)
        loop.sync_context_attachments(include_mcp=True)
        refresh_extensions_basic()
        return records

    loop.extension_refresh = refresh_extensions_basic
    loop.plugin_reload = reload_plugins
    services = RuntimeServices(
        redactor=redactor,
        local_policy=policy,
        approval_policy=approval_policy,
        principal=principal,
        context_manager=context_manager,
        persistence=PersistenceServices(
            memory_store=memory_store,
            working_context_store=working_context_store,
            context_checkpoint_store=context_checkpoint_store,
            context_checkpoint_coordinator=context_coordinator,
            sidechains=cast(
                Optional[SidechainStore], getattr(manager, "sidechains", None)
            ),
            shell_jobs=shell_jobs,
            auto_memory=auto_memory,
        ),
        rule_loader=rule_loader,
    )
    RuntimeServiceBinder(services).bind(loop=loop, subagents=manager)
    tooling = Settings.from_config(config).tooling
    apply_catalog_policy(loop.registry, tooling)
    loop.tool_profile = configured_tool_names(
        tooling, all_names=loop.registry.names())
    skill_manager.update_runtime_context(
        available_tools=(
            loop.tool_profile
            if loop.tool_profile is not None else loop.registry.names()),
    )
    await skill_manager.prewarm_usage_async()
    return loop, manager
