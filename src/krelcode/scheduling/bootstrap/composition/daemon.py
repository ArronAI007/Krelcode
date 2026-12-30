"""Daemon worker and compatibility parser composition."""
from __future__ import annotations

import argparse
from dataclasses import replace
from typing import TYPE_CHECKING, cast

from krelcode.core.redact import SecretRedactor
from krelcode.core.layout import WorkspaceLayout

from krelcode.decision.agent.prompt.prompt_surface_contract import PromptSurfaceExecutor
from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.decision.agent.context.context_checkpoint_ports import CheckpointLoopPort
from krelcode.decision.agent.turn.assemble.runtime_services import MCPServicePort
from krelcode.execution.capabilities import CapabilityRegistry
from krelcode.contracts.identity import RuntimeSandboxBinding
from krelcode.scheduling.runtime.execution.resources import LocalRuntimeResourceRegistry, RuntimeResourceAdapter
from krelcode.scheduling.runtime.execution.task_runtime import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.external_state import LocalAuthoritativeQueryRegistry, WorkspaceAuthoritativeQuery
from krelcode.scheduling.runtime.environment import build_task_environment_contract
from krelcode.execution.skills import SkillManager
from krelcode.state.session.task_recovery import SessionTaskRecoveryVerifier
from krelcode.state.session.continuation import SessionContinuationAdapter
from krelcode.state.session.recovery_resources import RuntimeResourceInventory
from krelcode.state.session.interactions import UserInputBroker
from krelcode.state.storage.execution_fence_store import LocalExecutionFenceStore
from krelcode.state.storage.business_document_store import LocalBusinessDocumentStore
from krelcode.state.storage.task_session_binding_store import LocalTaskSessionBindingStore
from krelcode.interfaces.ui.approval import ApprovalBroker
from ..parser import build_parser as _build_parser
from .mcp import build_mcp_roots, build_mcp_sampler, compose_mcp_config
from .gateways import (
    configured_agent_gateway_quota,
    install_agent_gateway,
    install_mcp_gateway,
    mcp_gateway_required,
)
from .gateways import install_strict_mcp_gateway
from .runtime import build_loop
if TYPE_CHECKING:
    from krelcode.scheduling.daemon.server import DaemonAgentRuntime
    from krelcode.scheduling.daemon.server_runtime import DaemonAgentRuntimeRequest

# re-exported from .daemon_support (public surface preserved)
from .daemon_environment import start_daemon_environment
from .daemon_support import _daemon_user_input_resolver as _daemon_user_input_resolver
def build_parser() -> argparse.ArgumentParser:
    """Backward-compatible import for tests and embedders.

    CLI ownership now lives in :mod:`krelcode.scheduling.entrypoints.main`.
    """
    return _build_parser()
async def build_daemon_agent_runtime(
    request: "DaemonAgentRuntimeRequest",
) -> "DaemonAgentRuntime":
    """Composition-root factory for daemon-owned subagent runtimes."""
    from krelcode.scheduling.daemon.server import DaemonAgentRuntime
    from krelcode.execution.mcp.supervisor import MCPSupervisor
    argv = ["--workspace", str(request.workspace_root)]
    if request.config_path is not None:
        argv += ["--config", str(request.config_path)]
    if request.no_sandbox:
        argv.append("--no-sandbox")
    if request.sandbox_backend:
        argv += ["--sandbox-backend", str(request.sandbox_backend)]
    if request.sandbox_network is True:
        argv.append("--sandbox-network")
    if request.auto_approve:
        argv.append("--auto-approve")
    if request.permission_mode:
        argv += ["--permission-mode", str(request.permission_mode)]
    args = build_parser().parse_args(argv)
    # The daemon owns the concrete local manager; never recursively construct
    # an RPC client that points back at the same daemon process.
    args.daemon_worker = True
    approval_broker = ApprovalBroker()
    input_broker = UserInputBroker()
    loop, agents = await build_loop(
        args,
        request.config,
        log=request.log,
        approver=approval_broker.request,
        user_input_port=input_broker,
    )
    if (skill_runtime := loop.skill_manager) is not None:
        skill_runtime.update_runtime_context(project_id=str(request.workspace_root))
    redactor = loop.services.core.redactor or SecretRedactor()
    from krelcode.decision.local_policy import load_local_policy
    local_policy = load_local_policy(request.config)
    mcp_egress = request.config.get("mcp_egress")
    mcp_egress = mcp_egress if isinstance(mcp_egress, dict) else {}
    egress_allowed_domains = mcp_egress.get("allowed_domains") or ()
    if isinstance(egress_allowed_domains, str):
        egress_allowed_domains = (egress_allowed_domains,)
    supervisor = None
    if not args.no_mcp:
        supervisor = MCPSupervisor(
            loop.services.core.registry,
            log=request.log,
            sampler=build_mcp_sampler(loop.services.core.llm),
            roots=build_mcp_roots(loop.services.core.tool_context.workspace_root),
            redactor=redactor,
            prompt_surface_registry=loop.services.prompt.surface_registry,
            prompt_surface_executor=PromptSurfaceExecutor(),
            require_http_egress_proxy=local_policy.enabled,
            require_secret_refs=local_policy.enabled,
            call_observer=getattr(loop.services.core.llm, "metrics", None),
            default_egress_proxy_url=str(
                mcp_egress.get("proxy_url") or ""),
            default_egress_allowed_domains=egress_allowed_domains,
        )
        plugins = loop.services.extensions.plugins
        if plugins is None:
            raise RuntimeError("插件服务未初始化")
        mcp_config = compose_mcp_config(
            request.config, dict(plugins.mcp_servers))
        await supervisor.sync(mcp_config)
        loop.mcp_supervisor = cast(MCPServicePort, supervisor)
        loop.sync_context_attachments(include_mcp=True)
        shared_quota = loop.services.core.gateway_quota
        if mcp_gateway_required(
            policy_enforced=local_policy.enabled,
            server_statuses=supervisor.status(),
            mcp_config=mcp_config,
        ):
            if local_policy.enabled:
                install_strict_mcp_gateway(
                    loop,
                    supervisor,
                    local_policy,
                    quota=shared_quota,
                )
            else:
                install_mcp_gateway(loop, supervisor, quota=shared_quota)
    resources = LocalRuntimeResourceRegistry()
    resources.register(RuntimeResourceAdapter(
        "subagents",
        agents.shutdown,
    ))
    if supervisor is not None:
        resources.register(RuntimeResourceAdapter(
            "mcp",
            supervisor.close_all,
        ))
    lsp = loop.services.extensions.lsp
    if lsp is not None:
        resources.register(RuntimeResourceAdapter(
            "lsp",
            lsp.close,
        ))
    inventory = RuntimeResourceInventory(
        shell_jobs=loop.tool_context.shell_jobs,
        subagents=agents,
        mcp=supervisor,
        browser=loop.browser_runtime,
    )
    layout = WorkspaceLayout.for_workspace(request.workspace_root)
    runtime_state_path = layout.runtime_daemon_tasks
    authoritative_query = LocalAuthoritativeQueryRegistry()
    authoritative_query.register(
        "workspace",
        WorkspaceAuthoritativeQuery(request.workspace_root),
    )
    task_runtime = LocalTaskRuntime(
        state_path=runtime_state_path,
        state_directory=runtime_state_path.with_suffix(""),
        fence_store=LocalExecutionFenceStore(
            runtime_state_path.with_name("daemon-execution-fences.json")),
        authoritative_query=authoritative_query,
        recovery_verifier=SessionTaskRecoveryVerifier(
            loop, resource_verifier=inventory.verify),
        redactor=redactor,
    )
    continuation = SessionContinuationAdapter(
        cast(CheckpointLoopPort, loop),
        task_runtime=task_runtime,
        active_resource_provider=inventory.active_ids,
    )
    sandbox = loop.services.core.tool_context.sandbox
    environment_config = request.config.get("environment")
    if not isinstance(environment_config, dict):
        environment_config = {}
    sandbox_binding = RuntimeSandboxBinding()
    if sandbox is not None:
        limits = getattr(sandbox, "resource_limits", None)
        capabilities = getattr(sandbox, "environment_capabilities", None)
        isolation = getattr(capabilities, "isolation", "static")
        isolation_value = getattr(isolation, "value", str(isolation))
        contract_builder = getattr(sandbox, "environment_contract", None)
        environment_contract = (
            contract_builder(loop.services.core.tool_context.workspace_root)
            if callable(contract_builder) else None
        )
        if environment_contract is not None:
            environment_contract = build_task_environment_contract(
                environment_contract,
                str(environment_config.get("template") or "local"),
            )
            environment_contract = replace(
                environment_contract,
                metadata={
                    **dict(environment_contract.metadata),
                    **{
                        key: str(environment_config[key])
                        for key in (
                            "project_id", "workspace_id",
                            "retention",
                        )
                        if environment_config.get(key) not in (None, "")
                    },
                    **{
                        key: environment_config[key]
                        for key in (
                            "workspace_mounts",
                            "restore_required_files",
                            "dependency_snapshot",
                            "dependency_layer_id",
                            "image_digest",
                            "available_dependencies",
                        )
                        if key in environment_config
                    },
                },
            )
        sandbox_binding = replace(
            sandbox_binding,
            profile="daemon-workspace",
            backend=str(getattr(sandbox, "backend", "static")),
            enabled=True,
            network=bool(getattr(sandbox, "network", False)),
            permission_profile="workspace",
            write_scope="workspace",
            isolation_level=str(isolation_value),
            cpu_seconds=getattr(limits, "cpu_seconds", None),
            memory_mb=getattr(limits, "memory_mb", None),
            storage_mb=getattr(limits, "storage_mb", None),
            process_limit=getattr(limits, "process_limit", None),
            environment=environment_contract,
        )
    agent_runtime = AgentRuntime(
        loop,
        subagents=agents,
        task_runtime=task_runtime,
        strict_application_request=False,
        continuation=continuation,
        sandbox_binding=sandbox_binding,
        suspend_checker=lambda _task_id: tuple(
            item for item in inventory.active_ids()
            if item.startswith(("job:", "subagent:"))),
        approval_resolver=(
            lambda task_id, request_id, decision:
            approval_broker.resolve_for(request_id, decision) is not None
        ),
        user_input_resolver=_daemon_user_input_resolver(input_broker),
        task_session_bindings=LocalTaskSessionBindingStore(
            runtime_state_path.with_name(
                "task-session-bindings.json"),
        ),
        business_documents=LocalBusinessDocumentStore(
            runtime_state_path.with_name("business-documents.json"),
        ),
    )
    agent_gateway = install_agent_gateway(
        loop,
        task_runtime,
        sandbox_binding=sandbox_binding,
        quota=configured_agent_gateway_quota(
            policy_enforced=local_policy.enabled,
            quota=loop.services.core.gateway_quota),
        strict_policy=local_policy.enabled,
        mode=loop.services.core.gateway_mode,
    )
    skill_manager = cast(SkillManager, loop.skill_manager)
    definitions = loop.agent_definitions
    supervisor_status = getattr(supervisor, "status", None)
    capabilities = CapabilityRegistry(
        tools=loop.registry,
        mcp_servers=(
            supervisor_status if callable(supervisor_status) else None),
        skills=lambda: tuple(skill_manager.list()),
        agent_definitions=lambda: (
            tuple(definitions.list()) if definitions is not None else ()
        ),
    )
    environment_services = await start_daemon_environment(
        request,
        loop,
        agent_runtime,
        task_runtime,
        agent_gateway,
        supervisor,
        sandbox,
        layout,
        redactor,
        local_policy,
        environment_config,
        resources,
        runtime_state_path,
    )
    environment_runtime = environment_services.environment_runtime
    environment_lifecycle = environment_services.environment_lifecycle
    environment_pool = environment_services.environment_pool
    environment_reaper = environment_services.environment_reaper
    return DaemonAgentRuntime(
        task_runtime=task_runtime,
        resources=resources,
        bus=loop.services.core.bus,
        agents=agents,
        tool_context=loop.services.core.tool_context,
        redactor=redactor,
        mcp_supervisor=supervisor,
        agent_runtime=agent_runtime,
        agent_gateway=agent_gateway,
        capabilities=capabilities,
        environment_runtime=environment_runtime,
        environment_lifecycle=environment_lifecycle,
        environment_pool=environment_pool,
        environment_reaper=environment_reaper,
        loop=loop,
        tool_registry=loop.services.core.registry,
        tool_definition_trust=loop.dependencies.tool_definition_trust,
    )
