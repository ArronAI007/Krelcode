"""Daemon worker and compatibility parser composition."""

from __future__ import annotations

import argparse
import os
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Mapping, Optional, cast

from krelcode.core.redact import SecretRedactor

from ...agent.prompt.prompt_surface_contract import PromptSurfaceExecutor
from ...agent.turn.runtime import AgentRuntime
from ...agent.context.context_checkpoint_ports import CheckpointLoopPort
from ...agent.turn.runtime_services import MCPServicePort
from ...capabilities import CapabilityRegistry
from ...contracts.runtime import RuntimeSandboxBinding
from ...contracts.waiting import WaitExecutionPolicy
from ...contracts.environment_reuse_policy import EnvironmentReusePolicy
from ...runtime.execution import (
    LocalRuntimeResourceRegistry,
    LocalTaskRuntime,
    RuntimeResourceAdapter,
)
from ...runtime.execution.external_state import (
    LocalAuthoritativeQueryRegistry,
    WorkspaceAuthoritativeQuery,
)
from ...runtime.environment import (
    EnvironmentIdleReaper,
    EnvironmentPool,
    EnvironmentResourceRegistry,
    LocalEnvironmentProvisioner,
    build_task_environment_contract,
    install_runtime_environment_binders,
)
from ...safety.sandbox import ExecutionSandbox
from ...skills import SkillManager
from ...session.task_recovery import SessionTaskRecoveryVerifier
from ...session.continuation import SessionContinuationAdapter
from ...session.recovery_resources import RuntimeResourceInventory
from ...session.interactions import UserInputBroker
from ...safety.credentials import LocalCredentialBroker
from ...safety.egress import (
    LocalEgressProxyBroker,
    egress_enforcement_from_mapping,
)
from ...storage.artifact_store import LocalArtifactStore
from ...storage.evidence_store import LocalEvidenceStore
from ...storage.execution_fence_store import LocalExecutionFenceStore
from ...storage.durable_commit_store import LocalDurableCommitStore
from ...storage.business_document_store import LocalBusinessDocumentStore
from ...storage.session_commit_store import LocalSessionCommitStore
from ...storage.task_session_binding_store import (
    LocalTaskSessionBindingStore,
)
from ...storage.environment_template_store import (
    LocalEnvironmentTemplateRegistry,
)
from ...storage.dependency_delta_store import LocalDependencyDeltaStore
from ...storage.data_plane import LocalDataPlaneCatalog
from ...storage.state_objects import LocalStateObjectCatalog
from ...storage.catalog_lifecycle import LocalCatalogLifecyclePlanner
from ...observability.cost_governance import LocalCostLedger
from ...observability.task_cost_ledger import LocalTaskCostLedger
from ...storage.runtime_catalog import (
    register_existing_artifacts,
    register_existing_evidence,
    register_task_runtime_objects,
    register_workspace,
)
from ...tools.catalog_tool import AssetCatalogTool
from ...storage.state_pointer_store import LocalPartitionedStatePointerStore
from ...storage.derived_index_store import LocalDerivedIndexStore
from ...storage.object_references import LocalObjectReferenceRegistry
from ...storage.recovery_bundle_store import LocalTaskRecoveryBundleStore
from ...storage.checkpoint_metrics_store import LocalCheckpointMetricsStore
from ...storage.durable_execution_metrics_store import (
    LocalDurableExecutionMetricsStore,
)
from ...storage.project_semantics import LocalProjectSemanticGraph
from ...contracts.state_objects import StorageCapabilities
from ...session.memory_models import memory_storage_capabilities
from ...session.memory_models import memory_entry_state_object, MAX_ENTRIES
from ...contracts.knowledge import (
    knowledge_index_storage_capabilities,
    knowledge_storage_capabilities,
)
from ...runtime.state_consistency import (
    DurableCrossStoreCommitCoordinator,
)
from ...storage.project_workspace_store import (
    LocalPartitionedProjectWorkspaceStore,
)
from ...storage.session_affinity_store import LocalSessionAffinityStore
from ...storage.workspace_retention import WorkspaceRetentionReaper
from ...storage.wait_store import LocalWaitRecordStore
from ...runtime.environment.shared_cache import LocalWorkspaceSharedCache
from ...runtime.environment.workspace_storage import (
    LocalWorkspaceMaterializer,
    LocalWorkspaceViewResolver,
)
from ...runtime.environment.fencing import LocalWorkspaceFenceValidator
from ...contracts.workspace_storage import (
    WorkspaceDeploymentProfile,
    WorkspaceStoragePolicy,
)
from ...storage.object_storage_adapter import (
    LocalObjectStorageAdapter,
    LocalSharedFilesystemAdapter,
)
from ...storage.workspace_fencing_metrics_store import (
    LocalWorkspaceFencingMetricsStore,
)
from ...storage.workspace_publication_store import (
    LocalWorkspaceBranchPublishStore,
    LocalWorkspacePublicationService,
)
from ...storage.storage_lifecycle import (
    LocalStorageLifecycleReaper,
    LocalStorageLifecycleRegistry,
)
from ...storage.storage_lifecycle_metrics_store import (
    LocalStorageLifecycleMetricsStore,
)
from ...contracts.storage_lifecycle import (
    StorageLifecycleAction,
    StorageObjectKind,
)
from ...contracts.storage_scope import StorageAccessScope
from ...session.memory_retrieval import ProjectSemanticGraphMemoryAdapter
from ...storage.wake_store import LocalWakeInbox
from ...runtime.environment.events import (
    EnvironmentAuditLog,
    EnvironmentBusEventSink,
    CompositeEnvironmentEventSink,
    EnvironmentEventRecorder,
)
from ...runtime.environment.lifecycle import EnvironmentLifecycleDriver
from ...runtime.environment.mounts import LocalWorkspaceMountAdapter
from ...runtime.environment.prewarm import configure_prewarm_pools
from ...runtime.environment.api import LocalEnvironmentApi
from ...daemon.environment_gateway import EnvironmentHttpGateway
from ...ui.approval import ApprovalBroker
from ..parser import build_parser as _build_parser
from .mcp import build_mcp_roots, build_mcp_sampler, compose_mcp_config
from .gateways import (
    configured_agent_gateway_quota,
    install_agent_gateway,
    install_mcp_gateway,
)
from .gateways import install_enterprise_mcp_gateway
from .runtime import build_loop

if TYPE_CHECKING:
    from ...daemon.server import DaemonAgentRuntime, DaemonAgentRuntimeRequest


def _daemon_user_input_resolver(
    broker: UserInputBroker,
) -> Callable[[str, str, str, str], bool]:
    def resolve(
        task_id: str,
        request_id: str,
        content: str,
        action: str,
    ) -> bool:
        del task_id
        if action == "cancel":
            return broker.cancel_request(request_id)
        return broker.resolve(
            content, request_id=request_id).accepted

    return resolve


def build_parser() -> argparse.ArgumentParser:
    """Backward-compatible import for tests and embedders.

    CLI ownership now lives in :mod:`krelcode.entrypoints.main`.
    """
    return _build_parser()


async def build_daemon_agent_runtime(
    request: "DaemonAgentRuntimeRequest",
) -> "DaemonAgentRuntime":
    """Composition-root factory for daemon-owned subagent runtimes."""
    from ...daemon.server import DaemonAgentRuntime
    from ...mcp.supervisor import MCPSupervisor
    from ...mcp.task_runtime import TaskMCPRuntime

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
    redactor = loop.services.core.redactor or SecretRedactor()
    from ...config import load_managed_config
    from ...enterprise.policy import load_enterprise_policy
    enterprise_policy = load_enterprise_policy(
        load_managed_config(request.workspace_root))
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
            require_http_egress_proxy=enterprise_policy.enabled,
            require_secret_refs=enterprise_policy.enabled,
            call_observer=getattr(loop.services.core.llm, "metrics", None),
            default_egress_proxy_url=str(
                mcp_egress.get("proxy_url") or ""),
            default_egress_allowed_domains=egress_allowed_domains,
        )
        plugins = loop.services.extensions.plugins
        if plugins is None:
            raise RuntimeError("插件服务未初始化")
        await supervisor.sync(
            compose_mcp_config(request.config, dict(plugins.mcp_servers))
        )
        loop.mcp_supervisor = cast(MCPServicePort, supervisor)
        loop.sync_context_attachments(include_mcp=True)
        if enterprise_policy.enabled:
            install_enterprise_mcp_gateway(
                loop,
                supervisor,
                enterprise_policy,
            )
        else:
            install_mcp_gateway(loop, supervisor)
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
    runtime_state_path = (
        request.workspace_root
        / ".krelcode" / "runtime" / "daemon-tasks.json"
    )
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
                            "tenant_id", "project_id", "workspace_id",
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
            enterprise_enabled=enterprise_policy.enabled),
        enterprise_mode=enterprise_policy.enabled,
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
    storage_lifecycle_metrics_store = LocalStorageLifecycleMetricsStore(
        loop.tool_context.workspace_root
        / ".krelcode" / "storage" / "storage-metrics.jsonl"
    )
    storage_lifecycle_registry = LocalStorageLifecycleRegistry(
        loop.tool_context.workspace_root
        / ".krelcode" / "storage" / "lifecycle.sqlite3"
    )
    environment_runtime = LocalEnvironmentProvisioner(
        loop.tool_context.workspace_root,
        sandbox=cast(Optional[ExecutionSandbox], sandbox),
        redactor=redactor,
        supports_secret_broker=True,
        secret_delivery_modes=("env",),
        supports_browser=bool(getattr(
            getattr(loop.browser_runtime, "options", None),
            "enabled",
            False,
        )),
        state_root=(
            loop.tool_context.workspace_root
            / ".krelcode" / "environments"
        ),
        log=request.log,
    )
    environment_runtime.storage_lifecycle_registry = (
        storage_lifecycle_registry)
    environment_runtime.storage_lifecycle_metrics_store = (
        storage_lifecycle_metrics_store)
    agent_runtime.environment_runtime = environment_runtime
    credential_broker = LocalCredentialBroker(
        lambda reference, _request: os.environ.get(
            reference.reference, ""))
    egress_proxy = (
        LocalEgressProxyBroker(
            str(environment_config["egress_proxy_url"]),
            strict=enterprise_policy.enabled,
            enforcement_evidence=egress_enforcement_from_mapping(
                environment_config.get("egress_enforcement")
                if isinstance(
                    environment_config.get("egress_enforcement"), dict)
                else None),
        )
        if environment_config.get("egress_proxy_url") else None
    )
    from ...enterprise.agent_identity import AgentIdentityRegistry
    from ...safety.security_flow import RuleBasedOutboundDataGuard
    agent_identity_registry = (
        AgentIdentityRegistry(
            loop.tool_context.workspace_root
            / ".krelcode" / "enterprise" / "agent-identities.json"
        )
        if enterprise_policy.enabled else None
    )
    loop.services.core.tool_context.services = replace(
        loop.services.core.tool_context.services,
        credentials=credential_broker,
        agent_identity_registry=agent_identity_registry,
        outbound_data_guard=RuleBasedOutboundDataGuard(
            forbidden_fragments=redactor.secrets,
        ),
    )
    workspace_fencing_metrics_store = LocalWorkspaceFencingMetricsStore(
        loop.tool_context.workspace_root
        / ".krelcode" / "workspaces" / "fencing-metrics.jsonl"
    )
    artifact_store = LocalArtifactStore(
        loop.tool_context.workspace_root
        / ".krelcode" / "artifacts",
        metrics_store=workspace_fencing_metrics_store,
        lifecycle_metrics_store=storage_lifecycle_metrics_store,
        lifecycle_registry=storage_lifecycle_registry,
        require_scope=enterprise_policy.enabled,
    )
    tier_manager = getattr(task_runtime, "state_tier_manager", None)
    if tier_manager is not None:
        setattr(tier_manager, "metrics_store", storage_lifecycle_metrics_store)
    environment_resources = EnvironmentResourceRegistry()
    if supervisor is not None:
        task_mcp_runtime = TaskMCPRuntime(
            supervisor,
            loop.registry,
            environment_resources,
            sandbox=cast(Optional[ExecutionSandbox], sandbox),
            log=request.log,
        )
        attach_task_runtime = getattr(
            supervisor, "attach_task_runtime", None)
        if callable(attach_task_runtime):
            attach_task_runtime(task_mcp_runtime)
        environment_resources.add_binder(task_mcp_runtime.bind_environment)
    install_runtime_environment_binders(
        environment_resources,
        browser=loop.browser_runtime,
        lsp=loop.services.extensions.lsp,
    )
    lifecycle_events = CompositeEnvironmentEventSink((
        EnvironmentAuditLog(
            loop.tool_context.workspace_root
            / ".krelcode" / "environments" / "lifecycle.jsonl"),
        EnvironmentBusEventSink(loop.services.core.bus),
    ))
    environment_lifecycle = EnvironmentLifecycleDriver(
        environment_runtime,
        artifact_store=artifact_store,
        evidence_store=LocalEvidenceStore(
            loop.tool_context.workspace_root
            / ".krelcode" / "evidence",
            lifecycle_registry=storage_lifecycle_registry,
            lifecycle_metrics_store=storage_lifecycle_metrics_store,
            require_scope=enterprise_policy.enabled,
        ),
        credential_broker=credential_broker,
        egress_proxy=egress_proxy,
        event_recorder=EnvironmentEventRecorder(lifecycle_events),
        workspace_root=loop.tool_context.workspace_root,
        resources=environment_resources,
        strict_contract=bool(
            environment_config.get("strict_contract", True)),
    )
    environment_pool = EnvironmentPool(
        environment_runtime,
        environment_lifecycle,
        max_idle_per_contract=max(
            0, int(environment_config.get("pool_max_idle_per_contract", 2))),
        idle_ttl_seconds=max(
            1.0, float(environment_config.get(
                "pool_idle_ttl_seconds", 300.0))),
        workspace_metrics_store=workspace_fencing_metrics_store,
        reuse_policy=EnvironmentReusePolicy(
            allow_medium=bool(
                environment_config.get("reuse_allow_medium", True)),
            allow_high=bool(
                environment_config.get("reuse_allow_high", False)),
            allow_critical=False,
            allow_sensitive_data=bool(
                environment_config.get("reuse_allow_sensitive_data", False)),
            allow_network_enabled=bool(
                environment_config.get("reuse_allow_network", False)),
            allow_secret_bearing=bool(
                environment_config.get("reuse_allow_secrets", False)),
            require_cleanup_evidence_for_medium=bool(
                environment_config.get(
                    "reuse_require_cleanup_evidence_for_medium", True)),
        ),
    )
    def prewarm_metrics() -> Mapping[str, object]:
        snapshot = task_runtime.capacity_snapshot()
        tasks = next(
            (item for item in snapshot.resources if item.name == "tasks"),
            None,
        )
        return {
            "queued": tasks.queued if tasks is not None else 0,
            "queue_wait_p95_ms": snapshot.metrics.get(
                "queue_wait_p95_ms", 0.0),
        }

    environment_reaper = EnvironmentIdleReaper(
        environment_pool,
        interval_seconds=max(
            1.0, float(environment_config.get(
                "reaper_interval_seconds", 30.0))),
        log=request.log,
        snapshot_max_age_seconds=(
            float(environment_config["snapshot_max_age_seconds"])
            if environment_config.get("snapshot_max_age_seconds") is not None
            else None
        ),
        keep_latest_snapshots=max(
            0, int(environment_config.get(
                "keep_latest_snapshots", 1))),
        prewarm_metrics_provider=prewarm_metrics,
    )
    agent_runtime.environment_lifecycle = environment_lifecycle
    agent_runtime.environment_pool = environment_pool
    agent_runtime.environment_reaper = environment_reaper
    environment_template_registry = LocalEnvironmentTemplateRegistry(
        loop.tool_context.workspace_root
        / ".krelcode" / "environments" / "templates.json"
    )
    agent_runtime.environment_template_registry = environment_template_registry
    configure_prewarm_pools(
        environment_pool,
        environment_template_registry,
        (
            environment_config.get("prewarm_pools", [])
            if isinstance(environment_config.get("prewarm_pools"), list)
            else []
        ),
    )
    workspace_index = (
        loop.tool_context.workspace_root
        / ".krelcode" / "workspaces" / "index.json"
    )
    agent_runtime.workspace_store = LocalPartitionedProjectWorkspaceStore(
        workspace_index.parent,
        metrics_store=workspace_fencing_metrics_store,
        require_fence=True,
    )
    agent_runtime.workspace_store.import_legacy_index(workspace_index)
    agent_runtime.workspace_fencing_metrics_store = (
        workspace_fencing_metrics_store)
    setattr(
        task_runtime,
        "workspace_metrics_store",
        workspace_fencing_metrics_store,
    )
    agent_runtime.workspace_publication_service = (
        LocalWorkspacePublicationService(
            LocalWorkspaceBranchPublishStore(
                workspace_index.parent / "publications"),
            agent_runtime.workspace_store,
            metrics_store=workspace_fencing_metrics_store,
        )
    )
    agent_runtime.data_plane_port = LocalDataPlaneCatalog(
        loop.tool_context.workspace_root
        / ".krelcode" / "data-plane" / "resources.json",
        lifecycle_registry=storage_lifecycle_registry,
        metrics_store=storage_lifecycle_metrics_store,
    )
    state_object_catalog = LocalStateObjectCatalog(
        loop.tool_context.workspace_root
        / ".krelcode" / "state-objects" / "catalog.json",
        require_scope=enterprise_policy.enabled,
    )
    agent_runtime.cost_ledger = LocalCostLedger(
        loop.tool_context.workspace_root
        / ".krelcode" / "cost-ledger.jsonl",
        catalog=state_object_catalog,
    )
    agent_runtime.task_cost_ledger = LocalTaskCostLedger(
        loop.tool_context.workspace_root
        / ".krelcode" / "task-cost-ledger.jsonl",
    )
    for capability in (
        StorageCapabilities(
            backend="task_state_store",
            transactional=True,
            append_only=True,
            object_versioning=True,
            snapshot=True,
            consistency_model="cas",
        ),
        StorageCapabilities(
            backend="workspace_store",
            object_versioning=True,
            snapshot=True,
            consistency_model="optimistic_generation",
        ),
        StorageCapabilities(
            backend="artifact_store",
            object_versioning=True,
            snapshot=True,
            atomic_delete=True,
            consistency_model="content_addressed",
        ),
        StorageCapabilities(
            backend="checkpoint_store",
            transactional=True,
            object_versioning=True,
            snapshot=True,
            atomic_delete=True,
            consistency_model="cas",
        ),
        memory_storage_capabilities(),
        knowledge_storage_capabilities(),
        knowledge_index_storage_capabilities(),
        StorageCapabilities(
            backend="project_semantic_graph",
            graph_relations=True,
            object_versioning=True,
            snapshot=True,
            atomic_delete=True,
            consistency_model="graph_transaction",
        ),
        StorageCapabilities(
            backend="workspace_manifest",
            object_versioning=True,
            snapshot=True,
            atomic_delete=True,
            consistency_model="content_addressed",
        ),
        StorageCapabilities(
            backend="derived_index",
            object_versioning=True,
            snapshot=True,
            atomic_delete=True,
            consistency_model="eventual_search",
        ),
        StorageCapabilities(
            backend="shared_cache",
            object_versioning=True,
            snapshot=True,
            atomic_delete=True,
            consistency_model="eventual_search",
        ),
    ):
        state_object_catalog.register_capabilities(capability)
    agent_runtime.state_object_catalog = state_object_catalog
    derived_runtime = loop.derived_view_runtime
    if derived_runtime is not None:
        derived_runtime.state_object_catalog = state_object_catalog
    workspace_manifest = register_workspace(
        state_object_catalog,
        workspace_root=loop.tool_context.workspace_root,
        workspace_id=str(loop.tool_context.runtime.workspace_id or ""),
        tenant_id=str(getattr(
            getattr(loop.tool_context.runtime, "capability_grant", None),
            "tenant_id", "") or ""),
        principal_id=str(
            loop.tool_context.principal.subject
            if loop.tool_context.principal is not None else "local"),
    )
    register_task_runtime_objects(
        state_object_catalog,
        agent_runtime.task_runtime,
        workspace_root=loop.tool_context.workspace_root,
        workspace_id=workspace_manifest.workspace_id,
    )
    catalog_artifact_store = getattr(
        getattr(loop.services, "core", None), "artifact_store", None)
    if catalog_artifact_store is not None:
        catalog_artifact_store.state_object_catalog = state_object_catalog
        register_existing_artifacts(
            state_object_catalog,
            catalog_artifact_store,
            workspace_id=workspace_manifest.workspace_id,
        )
    environment_lifecycle.attach_state_object_catalog(state_object_catalog)
    register_existing_evidence(
        state_object_catalog,
        environment_lifecycle.artifact_transfer.evidence_store,
        workspace_id=workspace_manifest.workspace_id,
    )
    loop.services.core.registry.register(AssetCatalogTool(
        state_object_catalog,
        lifecycle_planner=LocalCatalogLifecyclePlanner(state_object_catalog),
    ))
    state_pointer_store = LocalPartitionedStatePointerStore(
        runtime_state_path.with_suffix("")
    )
    agent_runtime.derived_index_store = LocalDerivedIndexStore(
        loop.tool_context.workspace_root
        / ".krelcode" / "state-objects" / "derived-indexes.json",
        state_object_catalog=state_object_catalog,
    )
    agent_runtime.object_reference_registry = LocalObjectReferenceRegistry(
        loop.tool_context.workspace_root
        / ".krelcode" / "state-objects" / "references.json"
    )
    workspace_provisioner = getattr(
        environment_pool, "provisioner", None)
    if workspace_provisioner is not None:
        workspace_provisioner.object_reference_registry = (
            agent_runtime.object_reference_registry)
    task_runtime.recovery_bundle_store = LocalTaskRecoveryBundleStore(
        loop.tool_context.workspace_root
        / ".krelcode" / "state-objects" / "recovery-bundles"
    )
    task_runtime.checkpoint_metrics_store = LocalCheckpointMetricsStore(
        loop.tool_context.workspace_root
        / ".krelcode" / "state-objects"
        / "checkpoint-metrics.jsonl"
    )
    agent_runtime.durable_execution_metrics_store = (
        LocalDurableExecutionMetricsStore(
            loop.tool_context.workspace_root
            / ".krelcode" / "state-objects"
            / "durable-execution-metrics.jsonl"
        )
    )
    task_runtime.object_reference_registry = (
        agent_runtime.object_reference_registry
    )
    setattr(task_runtime, "state_pointer_store", state_pointer_store)
    setattr(
        task_runtime,
        "commit_coordinator",
        DurableCrossStoreCommitCoordinator(
            LocalDurableCommitStore(
                runtime_state_path.with_name("durable-commits.json"),
            ),
            owner=task_runtime.owner,
        ),
    )
    setattr(
        task_runtime,
        "session_commit_store",
        LocalSessionCommitStore(
            runtime_state_path.with_name("session-commits.json"),
        ),
    )
    agent_runtime.recover_pending_commits()
    memory_service = getattr(
        loop.services.core.tool_context.services, "memory", None)
    list_memory = getattr(memory_service, "list", None)
    if callable(list_memory):
        if hasattr(memory_service, "state_object_catalog"):
            setattr(
                memory_service,
                "state_object_catalog",
                state_object_catalog,
            )
        metadata_index = getattr(memory_service, "metadata_index", None)
        memory_runtime = getattr(metadata_index, "runtime_store", None)
        if metadata_index is not None and memory_runtime is not None:
            setattr(
                memory_runtime,
                "state_object_catalog",
                state_object_catalog,
            )
            memory_runtime.register_watermark(
                metadata_index.watermark())
        for entry in list_memory(limit=MAX_ENTRIES):
            state_object_catalog.put(memory_entry_state_object(entry))
    knowledge_service = getattr(
        loop.services.core.tool_context.services,
        "knowledge_retriever",
        None,
    )
    if knowledge_service is not None:
        knowledge_service.state_object_catalog = state_object_catalog
        knowledge_service.cost_ledger = agent_runtime.cost_ledger
        refresh = getattr(knowledge_service, "refresh", None)
        if callable(refresh):
            refresh()
    agent_runtime.project_semantic_graph = LocalProjectSemanticGraph(
        loop.tool_context.workspace_root
        / ".krelcode" / "semantics" / "project-graph.json",
        state_object_catalog=state_object_catalog,
    )
    memory_store = getattr(
        getattr(loop.services, "session", None), "memory", None)
    if memory_store is not None and getattr(
        memory_store, "retrieval_adapters", None
    ) is not None:
        adapters = memory_store.retrieval_adapters
        if getattr(adapters, "relation", None) is not None:
            memory_store.retrieval_adapters = replace(
                adapters,
                relation=ProjectSemanticGraphMemoryAdapter(
                    agent_runtime.project_semantic_graph),
            )
    shared_cache_config = request.config.get("shared_cache") or {}
    if not isinstance(shared_cache_config, dict):
        shared_cache_config = {}
    agent_runtime.shared_workspace_cache = LocalWorkspaceSharedCache(
        loop.tool_context.workspace_root
        / ".krelcode" / "shared-cache",
        max_bytes=int(shared_cache_config.get("max_bytes", 0) or 0),
        tenant_quota_bytes=int(
            shared_cache_config.get("tenant_quota_bytes", 0) or 0),
        metrics_store=storage_lifecycle_metrics_store,
        lifecycle_registry=storage_lifecycle_registry,
        state_object_catalog=state_object_catalog,
        require_scope=enterprise_policy.enabled,
    )
    agent_runtime.shared_workspace_cache.register_catalog_entries()
    if workspace_provisioner is not None:
        workspace_provisioner.shared_cache = (
            agent_runtime.shared_workspace_cache)
    workspace_storage_config = (
        request.config.get("workspace_storage") or {})
    if not isinstance(workspace_storage_config, dict):
        workspace_storage_config = {}
    remote_object_enabled = bool(
        workspace_storage_config.get(
            "remote_object_storage_enabled", False))
    object_store = (
        LocalObjectStorageAdapter(
            loop.tool_context.workspace_root
            / ".krelcode" / "object-store")
        if remote_object_enabled else None
    )
    shared_filesystem_enabled = bool(
        workspace_storage_config.get(
            "shared_filesystem_enabled", False))
    shared_filesystem = (
        LocalSharedFilesystemAdapter(Path(
            workspace_storage_config.get("shared_filesystem_root")
            or (
                loop.tool_context.workspace_root
                / ".krelcode" / "shared-filesystem"
            )
        ))
        if shared_filesystem_enabled else None
    )
    agent_runtime.workspace_storage_policy = WorkspaceStoragePolicy()
    agent_runtime.workspace_deployment_profile = WorkspaceDeploymentProfile(
        remote_object_storage_enabled=remote_object_enabled,
        shared_filesystem_enabled=shared_filesystem_enabled,
        object_storage_backend=(
            "local-object-adapter" if object_store is not None else ""),
        shared_filesystem_root=(
            str(shared_filesystem.root)
            if shared_filesystem is not None else ""),
    )
    agent_runtime.workspace_view_resolver = LocalWorkspaceViewResolver(
        agent_runtime.workspace_store,
        object_store=object_store,
        shared_filesystem=shared_filesystem,
    )
    agent_runtime.workspace_materializer = LocalWorkspaceMaterializer(
        object_store=object_store,
        shared_filesystem=shared_filesystem,
        shared_cache=agent_runtime.shared_workspace_cache,
    )
    setattr(task_runtime, "state_object_catalog", state_object_catalog)
    environment_pool.workspace_store = agent_runtime.workspace_store
    environment_pool.require_workspace_ownership = True
    environment_pool.dependency_delta_store = LocalDependencyDeltaStore(
        loop.tool_context.workspace_root
        / ".krelcode" / "environments" / "dependency-deltas.jsonl"
    )
    environment_api = LocalEnvironmentApi(
        pool=environment_pool,
        template_registry=environment_template_registry,
        workspace_store=agent_runtime.workspace_store,
        workspace_fence_validator=LocalWorkspaceFenceValidator(
            agent_runtime.workspace_store,
            execution_fence_validator=getattr(
                task_runtime, "validate_execution_fence", None),
            task_state_lookup=getattr(task_runtime, "inspect", None),
            metrics_store=workspace_fencing_metrics_store,
        ),
    )
    http_gateway = None
    if bool(environment_config.get("http_gateway_enabled", False)):
        http_gateway = EnvironmentHttpGateway(
            environment_api,
            host=str(
                environment_config.get("http_gateway_host", "127.0.0.1")),
            port=int(environment_config.get("http_gateway_port", 0) or 0),
            bearer_token=str(
                environment_config.get("http_gateway_token") or ""),
        ).start()
        request.log(
            f"[environment] HTTP gateway: {http_gateway.base_url}")
    agent_runtime.affinity_store = LocalSessionAffinityStore(
        loop.tool_context.workspace_root
        / ".krelcode" / "workspaces" / "sessions.json"
    )
    agent_gateway.bind_affinity_store(agent_runtime.affinity_store)
    wait_store = LocalWaitRecordStore(
        loop.tool_context.workspace_root
        / ".krelcode" / "runtime" / "waits.json"
    )
    wait_policy_raw = environment_config.get("wait_policy")
    wait_policy = WaitExecutionPolicy.from_mapping(
        wait_policy_raw if isinstance(wait_policy_raw, Mapping) else {})
    wake_inbox = LocalWakeInbox(
        loop.tool_context.workspace_root
        / ".krelcode" / "runtime" / "wake-inbox.json"
    )
    wait_executor = agent_runtime.configure_wait_control(
        wait_store=wait_store,
        wake_inbox=wake_inbox,
        policy=wait_policy,
    )
    def artifact_lifecycle_handler(
        record: object,
        action: StorageLifecycleAction,
    ) -> bool:
        object_id = str(getattr(record, "object_id", "") or "")
        if not object_id:
            return False
        record_scope = getattr(record, "scope", None)
        scope = StorageAccessScope(
            tenant_id=str(getattr(record_scope, "tenant_id", "") or ""),
            principal_id=str(
                getattr(record_scope, "principal_id", "") or ""),
            project_id=str(getattr(record_scope, "project_id", "") or ""),
            workspace_id=str(getattr(record_scope, "project_id", "") or ""),
            session_id=str(getattr(record_scope, "session_id", "") or ""),
            task_id=str(getattr(record_scope, "task_id", "") or ""),
            strict=enterprise_policy.enabled,
        )
        if action is StorageLifecycleAction.DELETE:
            return artifact_store.delete(object_id, scope=scope)
        if action is StorageLifecycleAction.ARCHIVE_COLD:
            artifact_store.transition(object_id, "archived", scope=scope)
            return True
        return True

    def snapshot_lifecycle_handler(
        record: object,
        action: StorageLifecycleAction,
    ) -> bool:
        if action is StorageLifecycleAction.DELETE:
            return environment_runtime.delete_snapshot(
                str(getattr(record, "object_id", "") or ""),
                str(getattr(record, "location", "") or ""),
            )
        return True

    def cache_lifecycle_handler(
        record: object,
        action: StorageLifecycleAction,
    ) -> bool:
        if action is StorageLifecycleAction.DELETE:
            delete = getattr(
                agent_runtime.shared_workspace_cache, "delete_entry", None)
            return bool(delete(
                str(getattr(record, "object_id", "") or ""))
                if callable(delete) else False)
        return True

    def resource_lifecycle_handler(
        record: object,
        action: StorageLifecycleAction,
    ) -> bool:
        if action is StorageLifecycleAction.DELETE:
            delete = getattr(agent_runtime.data_plane_port, "delete", None)
            return bool(delete(
                str(getattr(record, "object_id", "") or ""))
                if callable(delete) else False)
        return True

    storage_lifecycle_reaper = LocalStorageLifecycleReaper(
        storage_lifecycle_registry,
        handlers={
            StorageObjectKind.ARTIFACT: artifact_lifecycle_handler,
            StorageObjectKind.EVIDENCE: artifact_lifecycle_handler,
            StorageObjectKind.SNAPSHOT: snapshot_lifecycle_handler,
            StorageObjectKind.CACHE: cache_lifecycle_handler,
            StorageObjectKind.RESOURCE: resource_lifecycle_handler,
        },
        metrics_store=storage_lifecycle_metrics_store,
        reference_count_provider=getattr(
            agent_runtime.object_reference_registry,
            "strong_reference_count",
            None,
        ),
        cost_ledger=agent_runtime.cost_ledger,
    )
    agent_runtime.storage_lifecycle_registry = storage_lifecycle_registry
    agent_runtime.storage_lifecycle_reaper = storage_lifecycle_reaper
    agent_runtime.storage_lifecycle_metrics_store = (
        storage_lifecycle_metrics_store)
    workspace_retention_reaper = WorkspaceRetentionReaper(
        agent_runtime.workspace_store,
        interval_seconds=3600.0,
        log=request.log,
        wait_store=wait_store,
        wake_inbox=wake_inbox,
        environment_pool=environment_pool,
        storage_lifecycle_reaper=storage_lifecycle_reaper,
    )
    agent_runtime.workspace_retention_reaper = workspace_retention_reaper
    agent_runtime.workspace_mount_port = LocalWorkspaceMountAdapter()

    async def close_environment_runtime() -> None:
        if http_gateway is not None:
            http_gateway.stop()
        await wait_executor.stop()
        await storage_lifecycle_reaper.stop()
        await workspace_retention_reaper.stop()
        await environment_reaper.stop()
        await environment_pool.close()

    resources.register(RuntimeResourceAdapter(
        "environment_pool",
        close_environment_runtime,
    ))
    await environment_reaper.start()
    await storage_lifecycle_reaper.start()
    await workspace_retention_reaper.start()
    await wait_executor.start()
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
    )
