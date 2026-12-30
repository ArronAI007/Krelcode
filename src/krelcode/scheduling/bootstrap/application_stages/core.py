"""Core agent, policy, audit, and MCP runtime construction."""
from __future__ import annotations
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Mapping, Optional, cast
from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.execution.capabilities import CapabilityRegistry
from krelcode.contracts.waiting import WaitExecutionPolicy
from krelcode.core.errors import ConfigError
from krelcode.core.layout import WorkspaceLayout
from krelcode.core.redact import SecretRedactor
from krelcode.decision.governance.audit.audit import AuditError, ComplianceAuditor
from krelcode.decision.local_policy import LocalPolicyError, PolicyViolation
from krelcode.scheduling.gateway.agent import AgentGateway
from krelcode.observability import ObservabilitySink
from krelcode.execution.mcp.supervisor import MCPSupervisor
from krelcode.execution.mcp.task_runtime import TaskMCPRuntime
from krelcode.scheduling.runtime.execution.task_runtime import LocalTaskRuntime
from krelcode.scheduling.runtime.environment import EnvironmentIdleReaper, EnvironmentPool, EnvironmentResourceRegistry, LocalEnvironmentProvisioner, install_runtime_environment_binders
from krelcode.scheduling.runtime.environment.events import EnvironmentAuditLog, EnvironmentBusEventSink, CompositeEnvironmentEventSink, EnvironmentEventRecorder
from krelcode.scheduling.runtime.environment.lifecycle import EnvironmentLifecycleDriver
from krelcode.scheduling.runtime.environment.prewarm import configure_prewarm_pools
from krelcode.scheduling.runtime.environment.api import LocalEnvironmentApi
from krelcode.execution.safety.sandbox import ExecutionSandbox, SandboxError
from krelcode.execution.safety.sandbox_runtime import ContainerSessionManager
from krelcode.state.storage.artifact_store import LocalArtifactStore
from krelcode.state.storage.evidence_store import LocalEvidenceStore
from krelcode.state.storage.durable_commit_store import LocalDurableCommitStore
from krelcode.scheduling.runtime.execution.session_commit import SessionCommitService, SessionTaskRuntimePort
from krelcode.state.storage.session_commit_store import LocalSessionCommitStore
from krelcode.state.storage.environment_template_store import LocalEnvironmentTemplateRegistry
from krelcode.state.storage.dependency_delta_store import LocalDependencyDeltaStore
from krelcode.state.storage.data_plane import LocalDataPlaneCatalog
from krelcode.state.storage.state_objects import LocalStateObjectCatalog
from krelcode.observability.cost_governance import LocalCostLedger
from krelcode.observability.task_cost_ledger import LocalTaskCostLedger
from krelcode.state.storage.runtime_catalog import register_existing_artifacts, register_existing_evidence, register_task_runtime_objects, register_workspace
from krelcode.execution.tools.catalog_profiles import apply_catalog_policy, configured_tool_names
from krelcode.state.storage.state_pointer_store import LocalPartitionedStatePointerStore
from krelcode.state.storage.derived_index_store import LocalDerivedIndexStore
from krelcode.state.storage.object_references import LocalObjectReferenceRegistry
from krelcode.state.storage.recovery_bundle_store import LocalTaskRecoveryBundleStore
from krelcode.state.storage.checkpoint_metrics_store import LocalCheckpointMetricsStore
from krelcode.state.storage.durable_execution_metrics_store import LocalDurableExecutionMetricsStore
from krelcode.state.storage.project_semantics import LocalProjectSemanticGraph
from krelcode.contracts.state_objects import StorageCapabilities
from krelcode.state.session.memory_models import memory_storage_capabilities
from krelcode.state.session.memory_models import memory_entry_state_object, MAX_ENTRIES
from krelcode.contracts.knowledge_state_objects import (
    knowledge_index_storage_capabilities,
    knowledge_storage_capabilities,
)
from krelcode.scheduling.runtime.state_consistency import DurableCrossStoreCommitCoordinator
from krelcode.state.storage.project_workspace_store import LocalPartitionedProjectWorkspaceStore
from krelcode.state.storage.session_affinity_store import LocalSessionAffinityStore
from krelcode.state.storage.wait_store import LocalWaitRecordStore
from krelcode.scheduling.runtime.environment.shared_cache import LocalWorkspaceSharedCache
from krelcode.scheduling.runtime.environment.workspace_storage import LocalWorkspaceMaterializer, LocalWorkspaceViewResolver
from krelcode.scheduling.runtime.environment.fencing import LocalWorkspaceFenceValidator
from krelcode.contracts.workspace_storage import WorkspaceDeploymentProfile, WorkspaceStoragePolicy
from krelcode.contracts.environment_reuse_policy import EnvironmentReusePolicy
from krelcode.state.session.memory_retrieval import ProjectSemanticGraphMemoryAdapter
from krelcode.state.storage.object_storage_adapter import LocalObjectStorageAdapter, LocalSharedFilesystemAdapter
from krelcode.state.storage.workspace_fencing_metrics_store import LocalWorkspaceFencingMetricsStore
from krelcode.state.storage.workspace_publication_store import LocalWorkspaceBranchPublishStore, LocalWorkspacePublicationService
from krelcode.state.storage.wake_store import LocalWakeInbox
from krelcode.interfaces.webui.service import WebUIService
from krelcode.observability.retention import SLOBackgroundMonitor
from krelcode.observability.settings import SLOConfig
from .core_infrastructure import wire_runtime_infrastructure
from .core_execution import build_core_execution
from .core_lifecycle import start_core_lifecycle
from .core_mcp import build_core_mcp_runtime
from .core_surfaces import build_core_surfaces
from krelcode.scheduling.daemon.environment_gateway import EnvironmentHttpGateway
from ..composition import RuntimeServiceBinder, event_delivery, build_loop
from ..composition.model_switcher import SubagentManagerPort
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from .context import (
    ApplicationBuildContext,
    BuildStageError,
    RuntimeConfigComposer,
)
from .interactions import InteractionServices

@dataclass(frozen=True)
class CoreServices:
    """Runtime objects that exist for the whole application lifetime."""

    loop: AgentLoop
    subagents: SubagentManagerPort
    runtime: AgentRuntime
    supervisor: MCPSupervisor
    redactor: SecretRedactor
    auditor: Optional[ComplianceAuditor]
    observability: Optional[ObservabilitySink]
    webui: Optional[WebUIService]
    config: RuntimeConfigComposer
    binder: RuntimeServiceBinder
    capabilities: CapabilityRegistry
    agent_gateway: AgentGateway
    environment_runtime: LocalEnvironmentProvisioner
    environment_lifecycle: EnvironmentLifecycleDriver
    environment_pool: EnvironmentPool
    environment_reaper: EnvironmentIdleReaper
    slo_monitor: Optional[SLOBackgroundMonitor] = None

async def build_core_services(
    context: ApplicationBuildContext,
    interactions: InteractionServices,
) -> CoreServices:
    """Build the agent loop, local audit boundary, MCP and AgentRuntime."""
    approval = interactions.approval_broker
    try:
        loop, subagents = await build_loop(
            context.args,
            context.config,
            log=context.note,
            approver=approval.request if approval is not None else None,
            user_input_port=interactions.input_broker,
            local_policy=context.local_policy,
            principal=context.principal,
        )
    except SandboxError as exc:
        raise BuildStageError(f"Sandbox 配置错误: {exc}") from exc
    except (LocalPolicyError, PolicyViolation) as exc:
        raise BuildStageError(f"本地策略错误: {exc}") from exc
    except ConfigError as exc:
        raise BuildStageError(f"配置错误: {exc}") from exc

    binder_port = loop.runtime_service_binder
    if binder_port is None:
        raise BuildStageError("运行时服务绑定器未初始化")
    binder = cast(RuntimeServiceBinder, binder_port)
    redactor = binder.redactor
    binder.add_secret(getattr(loop.llm, "api_key", None))

    auditor: Optional[ComplianceAuditor] = None
    if context.local_policy.audit and bool(
        context.local_policy.audit.get("enabled", False)
    ):
        try:
            auditor = ComplianceAuditor.from_config(
                context.local_policy.audit,
                workspace=loop.tool_context.workspace_root,
                principal=(
                    context.principal.subject
                    if context.principal is not None else ""
                ),
                policy_version=context.local_policy.policy_version,
                redactor=redactor,
            )
            auditor.attach(loop.bus, policy=event_delivery.policies_for(context.settings).critical("audit"))
            loop.auditor = auditor
        except AuditError as exc:
            raise BuildStageError(f"本地审计错误: {exc}") from exc
    environment_settings = context.settings.environment
    environment_config = context.settings.section("environment")
    layout = WorkspaceLayout.for_workspace(
        loop.services.core.tool_context.workspace_root)
    runtime_state_path = layout.runtime_tasks

    mcp = await build_core_mcp_runtime(
        context,
        loop,
        input_broker=interactions.input_broker,
        redactor=redactor,
        auditor=auditor,
    )
    execution = await build_core_execution(
        context,
        loop,
        subagents,
        mcp,
        interactions,
        layout=layout,
        redactor=redactor,
        environment_config=environment_config,
    )
    runtime = execution.runtime
    supervisor = mcp.supervisor
    composer = mcp.composer
    agent_gateway = execution.agent_gateway
    sandbox = execution.sandbox
    surfaces = await build_core_surfaces(
        context,
        loop,
        redactor=redactor,
        runtime_release=execution.runtime_release,
        tool_names=execution.tool_names,
        auditor=auditor,
        supervisor=supervisor,
    )
    observability = surfaces.observability
    webui = surfaces.webui
    capability_registry = surfaces.capabilities
    skill_manager = surfaces.skill_manager
    infrastructure = wire_runtime_infrastructure(
        workspace_root=loop.tool_context.workspace_root,
        sandbox=cast(Optional[ExecutionSandbox], sandbox),
        redactor=redactor,
        browser_runtime=loop.browser_runtime,
        loop_services=loop.services.core.tool_context.services,
        local_policy=context.local_policy,
        environment_config=environment_config,
        note=context.note,
    )
    storage_lifecycle_metrics_store = (
        infrastructure.storage_lifecycle_metrics_store)
    storage_lifecycle_registry = infrastructure.storage_lifecycle_registry
    environment_runtime = infrastructure.environment_runtime
    runtime.environment_runtime = environment_runtime
    credential_broker = infrastructure.credential_broker
    egress_proxy = infrastructure.egress_proxy
    loop.services.core.tool_context.services = infrastructure.services
    environment_resources = EnvironmentResourceRegistry()
    task_mcp_runtime = TaskMCPRuntime(
        supervisor,
        loop.registry,
        environment_resources,
        sandbox=cast(Optional[ExecutionSandbox], sandbox),
        log=context.note,
    )
    supervisor.attach_task_runtime(task_mcp_runtime)
    environment_resources.add_binder(task_mcp_runtime.bind_environment)
    install_runtime_environment_binders(
        environment_resources,
        browser=loop.browser_runtime,
        lsp=loop.services.extensions.lsp,
    )
    lifecycle_events = CompositeEnvironmentEventSink((
        EnvironmentAuditLog(
            layout.environment_lifecycle),
        EnvironmentBusEventSink(loop.services.core.bus),
    ))
    workspace_fencing_metrics_store = LocalWorkspaceFencingMetricsStore(
        layout.workspace_fencing_metrics
    )
    state_tier_manager = getattr(
        runtime.task_runtime, "state_tier_manager", None)
    if state_tier_manager is not None:
        setattr(
            state_tier_manager,
            "metrics_store",
            storage_lifecycle_metrics_store,
        )
    artifact_store = LocalArtifactStore(
        layout.artifacts,
        metrics_store=workspace_fencing_metrics_store,
        lifecycle_metrics_store=storage_lifecycle_metrics_store,
        lifecycle_registry=storage_lifecycle_registry,
        require_scope=context.local_policy.enabled,
    )
    container_session_manager = None
    environment_sandbox = getattr(environment_runtime, "sandbox", None)
    container_runtime_policy = getattr(
        environment_sandbox, "runtime_policy", None)
    if container_runtime_policy is not None:
        container_session_manager = ContainerSessionManager(
            container_runtime_policy)
    environment_lifecycle = EnvironmentLifecycleDriver(
        environment_runtime,
        artifact_store=artifact_store,
        evidence_store=LocalEvidenceStore(
            layout.evidence,
            lifecycle_registry=storage_lifecycle_registry,
            lifecycle_metrics_store=storage_lifecycle_metrics_store,
            require_scope=context.local_policy.enabled,
        ),
        credential_broker=credential_broker,
        egress_proxy=egress_proxy,
        event_recorder=EnvironmentEventRecorder(lifecycle_events),
        workspace_root=loop.tool_context.workspace_root,
        resources=environment_resources,
        strict_contract=environment_settings.strict_contract,
        container_sessions=container_session_manager,
    )
    environment_pool = EnvironmentPool(
        environment_runtime,
        environment_lifecycle,
        max_idle_per_contract=(
            environment_settings.pool_max_idle_per_contract),
        idle_ttl_seconds=environment_settings.pool_idle_ttl_seconds,
        workspace_metrics_store=workspace_fencing_metrics_store,
        reuse_policy=EnvironmentReusePolicy(
            allow_medium=environment_settings.reuse_allow_medium,
            allow_high=environment_settings.reuse_allow_high,
            allow_critical=False,
            allow_sensitive_data=(
                environment_settings.reuse_allow_sensitive_data),
            allow_network_enabled=environment_settings.reuse_allow_network,
            allow_secret_bearing=environment_settings.reuse_allow_secrets,
            require_cleanup_evidence_for_medium=(
                environment_settings
                .reuse_require_cleanup_evidence_for_medium),
        ),
    )
    def prewarm_metrics() -> Mapping[str, object]:
        if runtime.task_runtime is None:
            return {"queued": 0, "queue_wait_p95_ms": 0.0}
        snapshot_builder = getattr(
            runtime.task_runtime, "capacity_snapshot", None)
        if not callable(snapshot_builder):
            return {"queued": 0, "queue_wait_p95_ms": 0.0}
        snapshot = snapshot_builder()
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
            1.0, environment_settings.reaper_interval_seconds or 30.0),
        log=context.note,
        snapshot_max_age_seconds=(
            environment_settings.snapshot_max_age_seconds or None),
        keep_latest_snapshots=(
            environment_settings.keep_latest_snapshots or 1),
        prewarm_metrics_provider=prewarm_metrics,
    )
    runtime.environment_lifecycle = environment_lifecycle
    runtime.environment_pool = environment_pool
    runtime.environment_reaper = environment_reaper
    environment_template_registry = LocalEnvironmentTemplateRegistry(
        layout.environment_templates
    )
    runtime.environment_template_registry = environment_template_registry
    configure_prewarm_pools(
        environment_pool,
        environment_template_registry,
        environment_settings.prewarm_pools,
    )
    workspace_index = (
        layout.workspace_index
    )
    workspace_store = LocalPartitionedProjectWorkspaceStore(
        workspace_index.parent,
        metrics_store=workspace_fencing_metrics_store,
        require_fence=True,
    )
    runtime.workspace_store = workspace_store
    workspace_store.import_legacy_index(workspace_index)
    runtime.workspace_fencing_metrics_store = (
        workspace_fencing_metrics_store)
    setattr(
        runtime.task_runtime,
        "workspace_metrics_store",
        workspace_fencing_metrics_store,
    )
    runtime.workspace_publication_service = LocalWorkspacePublicationService(
        LocalWorkspaceBranchPublishStore(
            workspace_index.parent / "publications"),
        workspace_store,
        metrics_store=workspace_fencing_metrics_store,
    )
    runtime.data_plane_port = LocalDataPlaneCatalog(
        layout.data_plane_resources,
        lifecycle_registry=storage_lifecycle_registry,
        metrics_store=storage_lifecycle_metrics_store,
    )
    state_object_catalog = LocalStateObjectCatalog(
        layout.state_object_catalog,
        require_scope=context.local_policy.enabled,
    )
    runtime.cost_ledger = LocalCostLedger(
        layout.cost_ledger,
        catalog=state_object_catalog,
    )
    runtime.task_cost_ledger = LocalTaskCostLedger(
        layout.task_cost_ledger,
    )
    for capability in (
        StorageCapabilities(
            backend="task_state_store",
            transactional=True,
            append_only=True,
            object_versioning=True,
            snapshot=True,
            atomic_delete=False,
            consistency_model="cas",
        ),
        StorageCapabilities(
            backend="workspace_store",
            object_versioning=True,
            snapshot=True,
            atomic_delete=False,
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
            full_text_search=False,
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
    runtime.state_object_catalog = state_object_catalog
    derived_runtime = loop.derived_view_runtime
    if derived_runtime is not None:
        derived_runtime.state_object_catalog = state_object_catalog
    workspace_manifest = register_workspace(
        state_object_catalog,
        workspace_root=loop.tool_context.workspace_root,
        workspace_id=str(loop.tool_context.runtime.workspace_id or ""),
        
        principal_id=str(
            loop.tool_context.principal.subject
            if loop.tool_context.principal is not None else "local"),
    )
    register_task_runtime_objects(
        state_object_catalog,
        runtime.task_runtime,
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
    apply_catalog_policy(loop.registry, context.settings.tooling)
    loop.tool_profile = configured_tool_names(context.settings.tooling, all_names=loop.registry.names())
    skill_manager.update_runtime_context(available_tools=loop.tool_profile or loop.registry.names())
    state_pointer_store = LocalPartitionedStatePointerStore(
        runtime_state_path.with_suffix("")
    )
    runtime.derived_index_store = LocalDerivedIndexStore(
        layout.state_object_derived_indexes,
        state_object_catalog=state_object_catalog,
    )
    runtime.object_reference_registry = LocalObjectReferenceRegistry(
        layout.state_object_references
    )
    workspace_provisioner = getattr(
        environment_pool, "provisioner", None)
    if workspace_provisioner is not None:
        workspace_provisioner.object_reference_registry = (
            runtime.object_reference_registry)
    setattr(
        runtime.task_runtime,
        "recovery_bundle_store",
        LocalTaskRecoveryBundleStore(
            layout.recovery_bundles
        ),
    )
    setattr(
        runtime.task_runtime,
        "checkpoint_metrics_store",
        LocalCheckpointMetricsStore(
            layout.checkpoint_metrics
        ),
    )
    runtime.durable_execution_metrics_store = (
        LocalDurableExecutionMetricsStore(
            layout.durable_execution_metrics
        )
    )
    setattr(
        runtime.task_runtime,
        "object_reference_registry",
        runtime.object_reference_registry,
    )
    setattr(runtime.task_runtime, "state_pointer_store", state_pointer_store)
    commit_coordinator = DurableCrossStoreCommitCoordinator(
        LocalDurableCommitStore(
            runtime_state_path.with_name("durable-commits.json"),
        ),
        owner=cast(LocalTaskRuntime, runtime.task_runtime).owner,
    )
    setattr(runtime.task_runtime, "commit_coordinator", commit_coordinator)
    session_envelopes = LocalSessionCommitStore(
        runtime_state_path.with_name("session-commits.json"),
    )
    setattr(runtime.task_runtime, "session_commit_store", session_envelopes)
    if runtime.business_documents is not None:
        runtime.session_commit = SessionCommitService(
            commit_coordinator,
            runtime.business_documents,
            cast(SessionTaskRuntimePort, runtime.task_runtime),
            session_envelopes,
        )
        runtime.recover_pending_commits()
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
        knowledge_service.cost_ledger = runtime.cost_ledger
        refresh = getattr(knowledge_service, "refresh", None)
        if callable(refresh):
            refresh()
    runtime.project_semantic_graph = LocalProjectSemanticGraph(
        layout.project_graph,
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
                    runtime.project_semantic_graph),
            )
    shared_cache_config = context.config.get("shared_cache") or {}
    if not isinstance(shared_cache_config, dict):
        shared_cache_config = {}
    runtime.shared_workspace_cache = LocalWorkspaceSharedCache(
        layout.shared_cache,
        max_bytes=int(shared_cache_config.get("max_bytes", 0) or 0),
        quota_bytes=int(
            shared_cache_config.get("quota_bytes", 0) or 0),
        metrics_store=storage_lifecycle_metrics_store,
        lifecycle_registry=storage_lifecycle_registry,
        state_object_catalog=state_object_catalog,
        require_scope=context.local_policy.enabled,
    )
    runtime.shared_workspace_cache.register_catalog_entries()
    if workspace_provisioner is not None:
        workspace_provisioner.shared_cache = (
            runtime.shared_workspace_cache)
    workspace_storage_config = context.settings.section("workspace_storage")
    if not isinstance(workspace_storage_config, dict):
        workspace_storage_config = {}
    remote_object_enabled = bool(
        workspace_storage_config.get(
            "remote_object_storage_enabled", False))
    object_store = (
        LocalObjectStorageAdapter(
            layout.object_store)
        if remote_object_enabled else None
    )
    shared_filesystem_enabled = bool(
        workspace_storage_config.get(
            "shared_filesystem_enabled", False))
    shared_filesystem = (
        LocalSharedFilesystemAdapter(Path(str(
            workspace_storage_config.get("shared_filesystem_root")
            or layout.shared_filesystem
        )))
        if shared_filesystem_enabled else None
    )
    runtime.workspace_storage_policy = WorkspaceStoragePolicy()
    runtime.workspace_deployment_profile = WorkspaceDeploymentProfile(
        remote_object_storage_enabled=remote_object_enabled,
        shared_filesystem_enabled=shared_filesystem_enabled,
        object_storage_backend=(
            "local-object-adapter" if object_store is not None else ""),
        shared_filesystem_root=(
            str(shared_filesystem.root)
            if shared_filesystem is not None else ""),
    )
    runtime.workspace_view_resolver = LocalWorkspaceViewResolver(
        runtime.workspace_store,
        object_store=object_store,
        shared_filesystem=shared_filesystem,
    )
    runtime.workspace_materializer = LocalWorkspaceMaterializer(
        object_store=object_store,
        shared_filesystem=shared_filesystem,
        shared_cache=runtime.shared_workspace_cache,
    )
    setattr(runtime.task_runtime, "state_object_catalog", state_object_catalog)
    environment_pool.workspace_store = workspace_store
    environment_pool.require_workspace_ownership = True
    environment_pool.dependency_delta_store = LocalDependencyDeltaStore(
        layout.environment_dependency_deltas
    )
    environment_api = LocalEnvironmentApi(
        pool=environment_pool,
        template_registry=environment_template_registry,
        workspace_store=workspace_store,
        workspace_fence_validator=LocalWorkspaceFenceValidator(
            workspace_store,
            execution_fence_validator=getattr(
                runtime.task_runtime, "validate_execution_fence", None),
            task_state_lookup=getattr(
                runtime.task_runtime, "inspect", None),
            metrics_store=workspace_fencing_metrics_store,
        ),
    )
    http_gateway = None
    if environment_settings.http_gateway_enabled:
        http_gateway = EnvironmentHttpGateway(
            environment_api,
            host=environment_settings.http_gateway_host or "127.0.0.1",
            port=environment_settings.http_gateway_port,
            bearer_token=environment_settings.http_gateway_token,
        ).start()
        context.note(
            f"[environment] HTTP gateway: {http_gateway.base_url}")
    runtime.affinity_store = LocalSessionAffinityStore(
        layout.workspace_sessions
    )
    agent_gateway.bind_affinity_store(runtime.affinity_store)
    wait_store = LocalWaitRecordStore(
        layout.runtime_waits
    )
    wait_policy_raw = environment_config.get("wait_policy")
    wait_policy = WaitExecutionPolicy.from_mapping(
        wait_policy_raw if isinstance(wait_policy_raw, Mapping) else {})
    wake_inbox = LocalWakeInbox(
        layout.runtime_wake_inbox
    )
    wait_executor = runtime.configure_wait_control(
        wait_store=wait_store,
        wake_inbox=wake_inbox,
        policy=wait_policy,
    )
    slo_section: object = {}
    observability_section = context.config.get("observability")
    if isinstance(observability_section, Mapping):
        slo_section = observability_section.get("slo") or {}
    slo_config = SLOConfig.from_mapping(
        slo_section if isinstance(slo_section, Mapping) else {})
    slo_monitor: Optional[SLOBackgroundMonitor] = None
    if slo_config.background_enabled:
        def _rollback_controller(batch_id: str, reason: str) -> object:
            orchestrator = getattr(runtime, "release_rollback", None)
            control = getattr(orchestrator, "control", None)
            method = getattr(control, "rollback", None)
            if not callable(method):
                raise RuntimeError("release rollback control unavailable")
            return method(batch_id, actor="slo-monitor", reason=reason)

        slo_monitor = SLOBackgroundMonitor(
            loop.tool_context.workspace_root,
            slo_config,
            incident_controller=getattr(runtime, "task_runtime", None),
            rollback_controller=_rollback_controller,
        )
    await start_core_lifecycle(
        context,
        runtime,
        environment_runtime=environment_runtime,
        environment_pool=environment_pool,
        environment_reaper=environment_reaper,
        artifact_store=artifact_store,
        storage_lifecycle_registry=storage_lifecycle_registry,
        storage_lifecycle_metrics_store=storage_lifecycle_metrics_store,
        wait_executor=wait_executor,
        http_gateway=http_gateway,
        wait_store=wait_store,
        wake_inbox=wake_inbox,
        workspace_store=workspace_store,
    )
    return CoreServices(
        loop=loop,
        subagents=subagents,
        runtime=runtime,
        supervisor=supervisor,
        redactor=redactor,
        auditor=auditor,
        observability=observability,
        webui=webui,
        config=composer,
        binder=binder,
        capabilities=capability_registry,
        agent_gateway=agent_gateway,
        environment_runtime=environment_runtime,
        environment_lifecycle=environment_lifecycle,
        environment_pool=environment_pool,
        environment_reaper=environment_reaper,
        slo_monitor=slo_monitor,
    )

__all__ = ["CoreServices", "build_core_services"]
