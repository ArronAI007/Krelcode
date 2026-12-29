"""Daemon-owned environment, storage and lifecycle assembly."""

from __future__ import annotations

from dataclasses import dataclass

import os
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Optional, cast

from ..environment_lifecycle import close_environment_runtime
from krelcode.contracts.waiting import WaitExecutionPolicy
from krelcode.contracts.environment_reuse_policy import EnvironmentReusePolicy
from krelcode.scheduling.runtime.execution.resources import RuntimeResourceAdapter
from krelcode.scheduling.runtime.environment import EnvironmentIdleReaper, EnvironmentPool, EnvironmentResourceRegistry, LocalEnvironmentProvisioner, install_runtime_environment_binders
from krelcode.execution.safety.sandbox import ExecutionSandbox
from krelcode.execution.safety.sandbox_runtime import ContainerSessionManager
from krelcode.execution.mcp.task_runtime import TaskMCPRuntime
from krelcode.execution.safety.credentials import LocalCredentialBroker
from krelcode.execution.safety.egress import LocalEgressProxyBroker, egress_enforcement_from_mapping
from krelcode.state.storage.artifact_store import LocalArtifactStore
from krelcode.state.storage.evidence_store import LocalEvidenceStore
from krelcode.state.storage.durable_commit_store import LocalDurableCommitStore
from krelcode.scheduling.runtime.execution.session_commit import SessionCommitService
from krelcode.state.storage.session_commit_store import LocalSessionCommitStore
from krelcode.state.storage.environment_template_store import LocalEnvironmentTemplateRegistry
from krelcode.state.storage.dependency_delta_store import LocalDependencyDeltaStore
from krelcode.state.storage.data_plane import LocalDataPlaneCatalog
from krelcode.state.storage.state_objects import LocalStateObjectCatalog
from krelcode.observability.cost_governance import LocalCostLedger
from krelcode.observability.task_cost_ledger import LocalTaskCostLedger
from krelcode.state.storage.runtime_catalog import register_existing_artifacts, register_existing_evidence, register_task_runtime_objects, register_workspace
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
from krelcode.state.storage.workspace_retention import WorkspaceRetentionReaper
from krelcode.state.storage.wait_store import LocalWaitRecordStore
from krelcode.scheduling.runtime.environment.shared_cache import LocalWorkspaceSharedCache
from krelcode.scheduling.runtime.environment.workspace_storage import LocalWorkspaceMaterializer, LocalWorkspaceViewResolver
from krelcode.scheduling.runtime.environment.fencing import LocalWorkspaceFenceValidator
from krelcode.contracts.workspace_storage import WorkspaceDeploymentProfile, WorkspaceStoragePolicy
from krelcode.state.storage.object_storage_adapter import LocalObjectStorageAdapter, LocalSharedFilesystemAdapter
from krelcode.state.storage.workspace_fencing_metrics_store import LocalWorkspaceFencingMetricsStore
from krelcode.state.storage.workspace_publication_store import LocalWorkspaceBranchPublishStore, LocalWorkspacePublicationService
from krelcode.state.storage.storage_lifecycle import LocalStorageLifecycleRegistry
from krelcode.state.storage.storage_lifecycle_metrics_store import LocalStorageLifecycleMetricsStore
from krelcode.state.session.memory_retrieval import ProjectSemanticGraphMemoryAdapter
from krelcode.state.storage.wake_store import LocalWakeInbox
from krelcode.scheduling.runtime.environment.events import EnvironmentAuditLog, EnvironmentBusEventSink, CompositeEnvironmentEventSink, EnvironmentEventRecorder
from krelcode.scheduling.runtime.environment.lifecycle import EnvironmentLifecycleDriver
from krelcode.scheduling.runtime.environment.mounts import LocalWorkspaceMountAdapter
from krelcode.scheduling.runtime.environment.prewarm import configure_prewarm_pools
from krelcode.scheduling.runtime.environment.api import LocalEnvironmentApi
from krelcode.scheduling.daemon.environment_gateway import EnvironmentHttpGateway
from .daemon_support import build_storage_lifecycle_reaper as build_storage_lifecycle_reaper

if TYPE_CHECKING:
    from krelcode.decision.agent.turn.entry.loop import AgentLoop
    from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
    from krelcode.core.layout import WorkspaceLayout
    from krelcode.core.redact import SecretRedactor
    from krelcode.scheduling.daemon.server_runtime import DaemonAgentRuntimeRequest
    from krelcode.decision.local_policy import LocalPolicy
    from krelcode.scheduling.gateway.agent import AgentGateway
    from krelcode.execution.mcp.supervisor import MCPSupervisor
    from krelcode.scheduling.runtime.execution.resources import LocalRuntimeResourceRegistry
    from krelcode.scheduling.runtime.execution.task_runtime import LocalTaskRuntime


@dataclass(frozen=True)
class DaemonEnvironmentServices:
    environment_runtime: LocalEnvironmentProvisioner
    environment_lifecycle: EnvironmentLifecycleDriver
    environment_pool: EnvironmentPool
    environment_reaper: EnvironmentIdleReaper


async def start_daemon_environment(
    request: "DaemonAgentRuntimeRequest",
    loop: "AgentLoop",
    agent_runtime: "AgentRuntime",
    task_runtime: "LocalTaskRuntime",
    agent_gateway: "AgentGateway",
    supervisor: "MCPSupervisor | None",
    sandbox: object | None,
    layout: "WorkspaceLayout",
    redactor: "SecretRedactor",
    local_policy: "LocalPolicy",
    environment_config: Mapping[str, Any],
    resources: "LocalRuntimeResourceRegistry",
    runtime_state_path: "Path",
) -> DaemonEnvironmentServices:
    storage_lifecycle_metrics_store = LocalStorageLifecycleMetricsStore(
        layout.storage_metrics,
    )
    storage_lifecycle_registry = LocalStorageLifecycleRegistry(
        layout.storage_lifecycle,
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
        state_root=layout.environments,
        log=request.log,
    )
    environment_runtime.storage_lifecycle_registry = (
        storage_lifecycle_registry)
    environment_runtime.storage_lifecycle_metrics_store = (
        storage_lifecycle_metrics_store)
    agent_runtime.environment_runtime = environment_runtime
    credential_prefix = str(request.credential_prefix or "")

    credential_broker = LocalCredentialBroker(
        lambda reference, _request: os.environ.get(
            f"{credential_prefix}{reference.reference}", ""))
    egress_proxy = (
        LocalEgressProxyBroker(
            str(environment_config["egress_proxy_url"]),
            strict=local_policy.enabled,
            enforcement_evidence=egress_enforcement_from_mapping(
                environment_config.get("egress_enforcement")
                if isinstance(
                    environment_config.get("egress_enforcement"), dict)
                else None),
        )
        if environment_config.get("egress_proxy_url") else None
    )
    from krelcode.decision.governance.agent_identity import AgentIdentityRegistry
    from krelcode.contracts.tool_execution import RuleBasedOutboundDataGuard
    agent_identity_registry = (
        AgentIdentityRegistry(
            layout.agent_identities,
    )
        if local_policy.enabled else None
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
        layout.workspace_fencing_metrics,
    )
    artifact_store = LocalArtifactStore(
        layout.artifacts,
        metrics_store=workspace_fencing_metrics_store,
        lifecycle_metrics_store=storage_lifecycle_metrics_store,
        lifecycle_registry=storage_lifecycle_registry,
        require_scope=local_policy.enabled,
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
            layout.environment_lifecycle),
        EnvironmentBusEventSink(loop.services.core.bus),
    ))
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
            require_scope=local_policy.enabled,
        ),
        credential_broker=credential_broker,
        egress_proxy=egress_proxy,
        event_recorder=EnvironmentEventRecorder(lifecycle_events),
        workspace_root=loop.tool_context.workspace_root,
        resources=environment_resources,
        strict_contract=bool(
            environment_config.get("strict_contract", True)),
        container_sessions=container_session_manager,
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
        layout.environment_templates,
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
    workspace_index = layout.workspace_index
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
        layout.data_plane_resources,
        lifecycle_registry=storage_lifecycle_registry,
        metrics_store=storage_lifecycle_metrics_store,
    )
    state_object_catalog = LocalStateObjectCatalog(
        layout.state_object_catalog,
        require_scope=local_policy.enabled,
    )
    agent_runtime.cost_ledger = LocalCostLedger(
        layout.cost_ledger,
        catalog=state_object_catalog,
    )
    agent_runtime.task_cost_ledger = LocalTaskCostLedger(
        layout.task_cost_ledger,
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
    state_pointer_store = LocalPartitionedStatePointerStore(
        runtime_state_path.with_suffix("")
    )
    agent_runtime.derived_index_store = LocalDerivedIndexStore(
        layout.state_object_derived_indexes,
        state_object_catalog=state_object_catalog,
    )
    agent_runtime.object_reference_registry = LocalObjectReferenceRegistry(
        layout.state_object_references,
    )
    workspace_provisioner = getattr(
        environment_pool, "provisioner", None)
    if workspace_provisioner is not None:
        workspace_provisioner.object_reference_registry = (
            agent_runtime.object_reference_registry)
    task_runtime.recovery_bundle_store = LocalTaskRecoveryBundleStore(
        layout.recovery_bundles,
    )
    task_runtime.checkpoint_metrics_store = LocalCheckpointMetricsStore(
        layout.checkpoint_metrics,
    )
    agent_runtime.durable_execution_metrics_store = (
        LocalDurableExecutionMetricsStore(
            layout.durable_execution_metrics,
    )
    )
    task_runtime.object_reference_registry = (
        agent_runtime.object_reference_registry
    )
    setattr(task_runtime, "state_pointer_store", state_pointer_store)
    commit_coordinator = DurableCrossStoreCommitCoordinator(
        LocalDurableCommitStore(
            runtime_state_path.with_name("durable-commits.json"),
        ),
        owner=task_runtime.owner,
    )
    setattr(task_runtime, "commit_coordinator", commit_coordinator)
    session_envelopes = LocalSessionCommitStore(
        runtime_state_path.with_name("session-commits.json"),
    )
    setattr(task_runtime, "session_commit_store", session_envelopes)
    if agent_runtime.business_documents is not None:
        agent_runtime.session_commit = SessionCommitService(
            commit_coordinator,
            agent_runtime.business_documents,
            task_runtime,
            session_envelopes,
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
                    agent_runtime.project_semantic_graph),
            )
    shared_cache_config = request.config.get("shared_cache") or {}
    if not isinstance(shared_cache_config, dict):
        shared_cache_config = {}
    agent_runtime.shared_workspace_cache = LocalWorkspaceSharedCache(
        layout.shared_cache,
        max_bytes=int(shared_cache_config.get("max_bytes", 0) or 0),
        quota_bytes=int(
            shared_cache_config.get("quota_bytes", 0) or 0),
        metrics_store=storage_lifecycle_metrics_store,
        lifecycle_registry=storage_lifecycle_registry,
        state_object_catalog=state_object_catalog,
        require_scope=local_policy.enabled,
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
            layout.object_store)
        if remote_object_enabled else None
    )
    shared_filesystem_enabled = bool(
        workspace_storage_config.get(
            "shared_filesystem_enabled", False))
    shared_filesystem = (
        LocalSharedFilesystemAdapter(Path(
            workspace_storage_config.get("shared_filesystem_root")
            or layout.shared_filesystem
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
        layout.environment_dependency_deltas,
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
        layout.workspace_sessions,
    )
    agent_gateway.bind_affinity_store(agent_runtime.affinity_store)
    wait_store = LocalWaitRecordStore(
        layout.runtime_waits,
    )
    wait_policy_raw = environment_config.get("wait_policy")
    wait_policy = WaitExecutionPolicy.from_mapping(
        wait_policy_raw if isinstance(wait_policy_raw, Mapping) else {})
    wake_inbox = LocalWakeInbox(
        layout.runtime_wake_inbox,
    )
    wait_executor = agent_runtime.configure_wait_control(
        wait_store=wait_store,
        wake_inbox=wake_inbox,
        policy=wait_policy,
    )
    storage_lifecycle_reaper = build_storage_lifecycle_reaper(
        storage_lifecycle_registry=storage_lifecycle_registry,
        storage_lifecycle_metrics_store=storage_lifecycle_metrics_store,
        artifact_store=artifact_store,
        environment_runtime=environment_runtime,
        agent_runtime=agent_runtime,
        policy_enforced=local_policy.enabled,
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
    resources.register(RuntimeResourceAdapter(
        "environment_pool",
        partial(
            close_environment_runtime,
            http_gateway=http_gateway,
            wait_executor=wait_executor,
            storage_lifecycle_reaper=storage_lifecycle_reaper,
            workspace_retention_reaper=workspace_retention_reaper,
            environment_reaper=environment_reaper,
            environment_pool=environment_pool,
        ),
    ))
    await environment_reaper.start()
    await storage_lifecycle_reaper.start()
    await workspace_retention_reaper.start()
    await wait_executor.start()
    return DaemonEnvironmentServices(
        environment_runtime=environment_runtime,
        environment_lifecycle=environment_lifecycle,
        environment_pool=environment_pool,
        environment_reaper=environment_reaper,
    )


__all__ = ["DaemonEnvironmentServices", "start_daemon_environment"]
