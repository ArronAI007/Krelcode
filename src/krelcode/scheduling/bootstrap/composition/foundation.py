"""First-stage runtime composition: policy, context, extensions and tools."""

from __future__ import annotations

from krelcode.core.settings import Settings
from krelcode.core.layout import WorkspaceLayout
import argparse
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, cast

from krelcode.decision.agent.context import ContextOptions, build_workspace_context_bundle
from krelcode.decision.agent.context.compression import DEFAULT_MAX_TOKENS as DEFAULT_CONTEXT_BUDGET
from krelcode.decision.agent.context.compression import ContextManager
from krelcode.decision.agent.pricing import default_budget_for
from krelcode.decision.agent.prompts import prompt_authoring_enabled_from_config, prompt_profile_from_config, prompt_release_id_from_config, resolve_prompt_profile
from krelcode.decision.agent.rules import RuleLoader
from krelcode.execution.browser.runtime import BrowserOptions, BrowserRuntime
from krelcode.contracts.degradation import apply_feature_degradation
from krelcode.contracts.service_ports import PrincipalPort
from krelcode.contracts.tool import RuntimeSnapshot, Tool, ToolContext
from krelcode.core.context_events import ContextWarning
from krelcode.core.events import EventBus
from krelcode.core.redact import SecretRedactor
from krelcode.decision.local_policy import LocalPolicy, PolicyViolation, load_local_policy
from krelcode.scheduling.jobs import ShellJobManager
from krelcode.decision.llm.base import LLMProvider
from krelcode.execution.lsp.manager import LSPManager, LSPOptions
from krelcode.execution.plugins.signing import PluginSignatureError
from krelcode.execution.plugins.trust import PluginTrustError, PluginTrustStore
from krelcode.execution.safety.approval_execution import Approver
from krelcode.contracts.approvals import ApprovalPolicy
from krelcode.execution.safety.sandbox import ExecutionSandbox
from krelcode.state.session.commands.custom import CustomCommandManager
from krelcode.state.session.memory import MemoryStore
from krelcode.state.session.memory_lineage import MemoryLineageRecorder
from krelcode.state.knowledge.embeddings import openai_embedding_from_config
from krelcode.state.session.memory_retrieval import LocalBm25MemoryAdapter, LocalEntityRelationMemoryAdapter, LocalHashingEmbeddingMemoryAdapter, MemoryVectorPort, RemoteEmbeddingMemoryAdapter, MemoryRetrievalAdapters
from krelcode.execution.skills import build_skill_runtime_tools, build_skill_tools
from krelcode.execution.tools.builtin.database_migration import MigrationOptions
from krelcode.execution.tools.builtin.notebook import NotebookOptions
from krelcode.execution.web.tools import WebOptions, WebRuntime

from krelcode.decision.agent.context.workspace import WorkspaceContext
from krelcode.decision.agent.prompt.prompt_release import ModelProfileCalibration
from krelcode.decision.agent.prompts import PromptProfileResolution
from krelcode.scheduling.daemon.options import DaemonOptions, resolve_daemon_options
from krelcode.execution.plugins.manager import PluginManager
from krelcode.execution.skills import SkillManager
from .extensions import (
    build_custom_command_manager,
    build_plugin_manager,
    build_skill_manager,
    configured_skill_paths,
)
from .model_switcher import load_prompt_calibrations
from .context_summary_model import apply_configured_summary_model
from .providers import build_llm
from .security import (
    _configured_features,
    _disabled_tools,
    build_execution_sandbox,
    announce_sandbox_degradation,
    build_policy,
    resolve_permission_mode,
    resolve_run_mode,
)


@dataclass(frozen=True)
class RuntimeFoundation:
    """Runtime-ready inputs shared by the agent loop and subagent plane."""

    workspace_root: Path
    local_policy: LocalPolicy
    bus: EventBus
    llm: LLMProvider
    redactor: SecretRedactor
    context_options: ContextOptions
    rule_loader: RuleLoader
    workspace_context: Optional[WorkspaceContext]
    prompt_authoring_enabled: bool
    prompt_profile_setting: str
    prompt_release_setting: str
    prompt_calibrations: Tuple[ModelProfileCalibration, ...]
    prompt_profile_resolution: PromptProfileResolution
    memory_store: MemoryStore
    base_skill_paths: List[object]
    custom_commands: CustomCommandManager
    plugin_manager: PluginManager
    plugin_tools: List[Tool]
    skill_manager: SkillManager
    skill_tools: List[Tool]
    context_manager: Optional[ContextManager]
    context_budget: Optional[int]
    sandbox: Optional[ExecutionSandbox]
    tool_context: ToolContext
    daemon_options: DaemonOptions
    daemon_owned: bool
    shell_jobs: object
    approval_policy: ApprovalPolicy
    lsp_manager: LSPManager
    web_runtime: WebRuntime
    browser_runtime: BrowserRuntime
    notebook_options: NotebookOptions
    migration_options: MigrationOptions


async def build_runtime_foundation(
    args: argparse.Namespace,
    config: Dict[str, Any],
    *,
    log: Callable[[str], None],
    approver: Optional[Approver],
    principal: Optional[PrincipalPort],
    local_policy: Optional[LocalPolicy],
) -> RuntimeFoundation:
    """Build policy, model, context, extension and execution foundations."""
    workspace_root = Path(args.workspace).resolve()
    policy = local_policy or load_local_policy(config)
    policy.validate_cli(args)
    bus = EventBus()
    llm = build_llm(args, config, log=log)
    providers_to_validate = getattr(llm, "provider_names", None)
    if isinstance(providers_to_validate, tuple) and providers_to_validate:
        for provider_name in providers_to_validate:
            policy.validate_provider(str(provider_name))
    else:
        policy.validate_provider(str(getattr(llm, "name", "") or ""))
    redactor = SecretRedactor()
    for api_key in getattr(llm, "api_keys", ()):
        redactor.add(api_key)
    redactor.add(getattr(llm, "api_key", None))
    context_options = ContextOptions.from_config(config.get("context"))
    rule_loader = RuleLoader(
        workspace_root,
        limits=context_options.rule_limits(),
        imports_enabled=context_options.rules_imports,
        redactor=redactor,
    )
    workspace_context: Optional[WorkspaceContext] = None
    if not args.no_context:
        workspace_context = await build_workspace_context_bundle(
            workspace_root, options=context_options, rule_loader=rule_loader
        )
        _log_rule_issues(workspace_context, log)
    prompt_authoring_enabled = prompt_authoring_enabled_from_config(config)
    prompt_profile_setting = prompt_profile_from_config(config)
    prompt_release_setting = prompt_release_id_from_config(config)
    prompt_calibrations = load_prompt_calibrations(config, workspace_root)
    prompt_profile_resolution = resolve_prompt_profile(
        llm,
        getattr(llm, "model", ""),
        configured=prompt_profile_setting,
        release_id=prompt_release_setting,
        calibrations=prompt_calibrations,
    )
    settings = Settings.from_config(config)
    for issue in settings.issue_texts():
        log(f"[config] {issue}")
    memory_settings = settings.memory
    memory_vector_adapter: MemoryVectorPort | None = None
    if memory_settings.vector_enabled:
        remote_model = openai_embedding_from_config({
            "embedding_model": memory_settings.embedding_model,
            "embedding_base_url": memory_settings.embedding_base_url,
            "embedding_api_key_env": memory_settings.embedding_api_key_env,
            "embedding_dimensions": memory_settings.embedding_dimensions,
        }) if memory_settings.embedding_model else None
        memory_vector_adapter = (
            RemoteEmbeddingMemoryAdapter(remote_model)
            if remote_model is not None
            else LocalHashingEmbeddingMemoryAdapter()
        )
    memory_store = MemoryStore(
        workspace_root,
        redactor=redactor,
        retrieval_adapters=MemoryRetrievalAdapters(
            bm25=(
                LocalBm25MemoryAdapter()
                if memory_settings.bm25_enabled else None
            ),
            vector=memory_vector_adapter,
            relation=(
                LocalEntityRelationMemoryAdapter()
                if memory_settings.relation_enabled else None
            ),
        ),
        revalidate_on_search=memory_settings.revalidate_on_search,
        ttl_seconds=memory_settings.ttl_days * 86_400.0,
        ttl_downweight_factor=memory_settings.ttl_downweight_factor,
    )
    memory_lineage = MemoryLineageRecorder(
        memory_store.memory_dir / "lineage.jsonl",
        user_path=memory_store.user_memory_dir / "lineage.jsonl")
    memory_store.attach_memory_operation_recorder(memory_lineage)
    memory_store.scrub_residuals_on_delete = (
        memory_settings.scrub_residuals_on_delete)
    bus.subscribe(memory_lineage.on_event)
    base_skill_paths = configured_skill_paths(args, config)
    custom_commands = build_custom_command_manager(config, workspace_root)
    plugin_manager = await _build_plugin_plane(
        args, config, workspace_root, policy=policy, log=log
    )
    plugin_tools = cast(List[Tool], list(plugin_manager.tools))
    skill_manager = build_skill_manager(
        args, config, plugin_paths=list(plugin_manager.skill_paths)
    )
    skill_tools = (
        build_skill_runtime_tools(skill_manager)
        if skill_manager.enabled else []
    )
    _log_extension_issues(plugin_manager, skill_manager, plugin_tools, log)
    context_manager: Optional[ContextManager] = None
    context_budget: Optional[int] = None
    if not args.no_compress:
        model_context = settings.context.for_model(
            str(getattr(llm, "name", "") or ""),
            str(getattr(llm, "model", "") or ""),
        )
        context_budget = (
            args.context_tokens
            or model_context.max_tokens
            or default_budget_for(getattr(llm, "model", None))
            or DEFAULT_CONTEXT_BUDGET
        )
        recent_window_messages = (
            model_context.recent_window_messages
            or settings.context.recent_window_messages or 10)
        recent_window_tokens = (
            model_context.recent_window_tokens
            or settings.context.recent_window_tokens or 4_000)
        context_manager = ContextManager(
            llm,
            max_tokens=context_budget,
            keep_recent=recent_window_messages,
            keep_recent_tokens=recent_window_tokens,
            redactor=redactor,
        )
        # 压缩摘要可换便宜模型（失败回退主模型且可见）；解析/构造在独立模块里
        summary_target = apply_configured_summary_model(
            context_manager, settings, config, llm)
        if summary_target.error:
            # 配置写错不能静默退回主模型，否则用户以为省了钱
            await bus.emit(ContextWarning(
                source="compact_summary_model",
                error=f"{summary_target.model}: {summary_target.error}"))
    sandbox = build_execution_sandbox(args, config, workspace_root)
    degradation_profile = settings.runtime.degradation_profile
    features, disabled_tools = apply_feature_degradation(
        degradation_profile,
        _configured_features(config),
        _disabled_tools(config),
    )
    if degradation_profile != "normal":
        log(
            f"[degradation] profile={degradation_profile} "
            f"core-based feature/tool reduction active")
    await announce_sandbox_degradation(bus, sandbox)
    tool_context = ToolContext(
        workspace_root=workspace_root,
        sandbox=sandbox,
        sandbox_enabled=sandbox is not None,
        runtime=RuntimeSnapshot(
            run_mode=resolve_run_mode(args),
            permission_mode=resolve_permission_mode(args, config, policy),
            features=features,
            disabled_tools=disabled_tools,
            managed_tool_allowlist=(
                frozenset(policy.allowed_tools) if policy.allowed_tools else None
            ),
            managed_tool_denylist=(
                frozenset(policy.disabled_tools) if policy.disabled_tools else None
            ),
        ),
        local_policy=policy,
        principal=principal,
    )
    daemon_options = resolve_daemon_options(args, config)
    daemon_owned = daemon_options.enabled and not bool(
        getattr(args, "daemon_worker", False)
    )
    shell_jobs: object
    if daemon_owned:
        from krelcode.scheduling.daemon.client import DaemonJobManager

        shell_jobs = DaemonJobManager(
            workspace_root,
            config_path=daemon_options.config_path,
            idle_timeout=daemon_options.idle_timeout,
            bus=bus,
            redactor=redactor,
        )
    else:
        shell_jobs = ShellJobManager(
            bus, workspace_root=workspace_root, redactor=redactor
        )
    approval_policy = build_policy(
        args,
        workspace_root,
        bus,
        approver=approver,
        config=config,
        local_policy=policy,
    )
    lsp_manager = LSPManager(
        workspace_root, options=LSPOptions.from_config(config.get("lsp"))
    )
    web_runtime, browser_runtime, notebook_options, migration_options = (
        _build_feature_runtimes(args, config)
    )
    if (
        web_runtime.options.enabled
        and web_runtime.options.search_enabled
        and not web_runtime.search_configured
    ):
        log(
            f"[web] web_search 未配置 {web_runtime.options.search_api_key_env}，"
            "已从工具目录隐藏；设置该环境变量或 [web_search] provider/api_key_env "
            "后重启启用（不需要搜索可设 [web_search] enabled=false）"
        )
    return RuntimeFoundation(
        workspace_root=workspace_root,
        local_policy=policy,
        bus=bus,
        llm=llm,
        redactor=redactor,
        context_options=context_options,
        rule_loader=rule_loader,
        workspace_context=workspace_context,
        prompt_authoring_enabled=prompt_authoring_enabled,
        prompt_profile_setting=prompt_profile_setting,
        prompt_release_setting=prompt_release_setting,
        prompt_calibrations=prompt_calibrations,
        prompt_profile_resolution=prompt_profile_resolution,
        memory_store=memory_store,
        base_skill_paths=base_skill_paths,
        custom_commands=custom_commands,
        plugin_manager=plugin_manager,
        plugin_tools=plugin_tools,
        skill_manager=skill_manager,
        skill_tools=skill_tools,
        context_manager=context_manager,
        context_budget=context_budget,
        sandbox=sandbox,
        tool_context=tool_context,
        daemon_options=daemon_options,
        daemon_owned=daemon_owned,
        shell_jobs=shell_jobs,
        approval_policy=approval_policy,
        lsp_manager=lsp_manager,
        web_runtime=web_runtime,
        browser_runtime=browser_runtime,
        notebook_options=notebook_options,
        migration_options=migration_options,
    )


async def _build_plugin_plane(
    args: argparse.Namespace,
    config: Dict[str, Any],
    workspace_root: Path,
    *,
    policy: LocalPolicy,
    log: Callable[[str], None],
) -> PluginManager:
    try:
        plugin_manager = build_plugin_manager(
            args, config, workspace_root, local_policy=policy
        )
        await plugin_manager.load()
        return plugin_manager
    except (PluginTrustError, PluginSignatureError) as exc:
        empty_store = PluginTrustStore(
            WorkspaceLayout.for_workspace(workspace_root).plugin_trust_disabled,
            load=False,
        )
        log(f"[plugins] 信任库无效，插件系统已 fail-closed 禁用: {exc}")
        return PluginManager(workspace_root, enabled=False, trust_store=empty_store)


def _log_rule_issues(
    workspace_context: WorkspaceContext,
    log: Callable[[str], None],
) -> None:
    rule_bundle = workspace_context.rule_bundle
    if rule_bundle is None:
        return
    for issue in rule_bundle.issues:
        log(f"[rules] 跳过 {issue.code}: {issue.path}: {issue.message}")


def _log_extension_issues(
    plugin_manager: PluginManager,
    skill_manager: SkillManager,
    plugin_tools: List[Tool],
    log: Callable[[str], None],
) -> None:
    if skill_manager.enabled:
        for skill_issue in skill_manager.issues:
            log(f"[skills] 跳过无效 skill: {skill_issue.path}: {skill_issue.message}")
    if plugin_manager.enabled:
        for plugin_issue in plugin_manager.issues:
            log(f"[plugins] 跳过问题: {plugin_issue.path}: {plugin_issue.message}")


def _deepseek_search_environ(
    config: Dict[str, Any],
    options: object,
) -> Optional[Dict[str, str]]:
    """Reuse a configured DeepSeek provider API key for DeepSeek Search."""
    if str(getattr(options, "search_provider", "")).lower() != "deepseek":
        return None
    env_key = str(
        getattr(options, "search_api_key_env", "")
        or "DEEPSEEK_API_KEY").strip()
    if not env_key or os.environ.get(env_key):
        return None
    providers = config.get("providers")
    if not isinstance(providers, dict):
        return None
    for section in providers.values():
        if not isinstance(section, dict):
            continue
        base_url = str(section.get("base_url") or "").casefold()
        model = str(section.get("model") or "").casefold()
        key = str(section.get("api_key") or "").strip()
        if key and (
            "api.deepseek.com" in base_url or model.startswith("deepseek")
        ):
            env = dict(os.environ)
            env[env_key] = key
            return env
    return None


def _build_feature_runtimes(
    args: argparse.Namespace,
    config: Dict[str, Any],
) -> tuple[WebRuntime, BrowserRuntime, NotebookOptions, MigrationOptions]:
    web_options = WebOptions.from_config(config.get("web"), config.get("web_search"))
    if getattr(args, "no_web", False):
        web_options = replace(web_options, enabled=False, search_enabled=False)
    web_runtime = WebRuntime.from_options(
        web_options,
        environ=_deepseek_search_environ(config, web_options),
    )
    browser_options = BrowserOptions.from_config(config.get("browser"))
    if getattr(args, "no_web", False) or getattr(args, "no_browser", False):
        browser_options = replace(browser_options, enabled=False)
    browser_runtime = BrowserRuntime.from_options(browser_options)
    notebook_options = NotebookOptions.from_config(config.get("notebook"))
    if getattr(args, "no_notebook", False):
        notebook_options = replace(notebook_options, enabled=False)
    migration_options = MigrationOptions.from_config(config.get("database"))
    if getattr(args, "no_database", False):
        migration_options = replace(migration_options, enabled=False)
    return web_runtime, browser_runtime, notebook_options, migration_options


__all__ = ["RuntimeFoundation", "build_runtime_foundation"]
