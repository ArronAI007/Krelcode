"""Core agent, policy, audit, and MCP runtime construction."""

from __future__ import annotations

import os
import sys
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Mapping, Optional, Sequence, cast

from ... import __version__
from ...agent.turn.runtime import AgentRuntime
from ...agent.context.context_checkpoint_ports import CheckpointLoopPort
from ...application.acceptance import DefaultAcceptanceEvaluator
from ...capabilities import CapabilityRegistry
from ...config import load_config_layers
from ...contracts.runtime import (
    HarnessReleaseIdentity,
    RunMode,
    RuntimeIdentity,
    RuntimeRetryPolicy,
    RuntimeSandboxBinding,
)
from ...contracts.waiting import WaitExecutionPolicy
from ...contracts.application import RiskLevel
from ...contracts.trace import TraceContext
from ...contracts.change_admission import (
    ChangeApproval,
    ChangeCandidate,
    ChangeType,
    EvaluationCheck,
    EvaluationReport,
    RollbackManifest,
)
from ...contracts.release_lifecycle import ReleaseBatchStatus
from ...core.errors import ConfigError
from ...core.redact import SecretRedactor
from ...enterprise.audit import AuditError, ComplianceAuditor
from ...enterprise.auth import AuthError
from ...enterprise.policy import EnterprisePolicyError, PolicyViolation
from ...gateway.agent import AgentGateway
from ...gateway.audit import ComplianceAuditGatewayAdapter
from ...governance.release_control import ReleaseControlPlane
from ...governance.release_rollback import ReleaseRollbackOrchestrator
from ...observability import ObservabilitySink, RunManifest
from ...observability.metric_export import InMemoryMetricExporter
from ...observability.models import stable_hash
from ...observability.settings import ObservabilityOptions
from ...mcp.supervisor import MCPSupervisor
from ...mcp.task_runtime import TaskMCPRuntime
from ...plugins import PluginManager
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
from ...session.memory import MemoryStore
from ...session.task_recovery import SessionTaskRecoveryVerifier
from ...session.continuation import SessionContinuationAdapter
from ...session.recovery_resources import RuntimeResourceInventory
from ...skills import SkillManager
from ...agent.turn.runtime_services import MCPServicePort, RuntimeServiceBinderPort
from ...safety.sandbox import ExecutionSandbox, SandboxError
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
from ...storage.release_lifecycle import LocalReleaseControlStore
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
from ...contracts.storage_lifecycle import (
    StorageLifecycleAction,
    StorageObjectKind,
)
from ...contracts.storage_scope import (
    StorageAccessScope,
    StorageScopeError,
    require_enterprise_access_scope,
)
from ...contracts.environment_reuse_policy import EnvironmentReusePolicy
from ...session.memory_retrieval import ProjectSemanticGraphMemoryAdapter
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
from ...storage.wake_store import LocalWakeInbox
from ...governance.change_pipeline import DefaultAdmissionGate
from ...governance.control_plane import DefaultControlPlane
from ...governance.control_plane.helpers import governance_for_change
from ...webui.service import WebUIOptions, WebUIService
from ...daemon.environment_gateway import EnvironmentHttpGateway
from ...session.elicitation_bridge import MCPElicitationBridge
from ...agent.prompt.prompt_surface_contract import PromptSurfaceExecutor
from ..composition import (
    RuntimeServiceBinder,
    build_loop,
    build_mcp_roots,
    build_mcp_sampler,
    build_runtime_release_manifest,
    configured_agent_gateway_quota,
    install_agent_gateway,
    install_enterprise_mcp_gateway,
    install_mcp_gateway,
)
from ..composition.model_switcher import SubagentManagerPort
from ...agent.turn.loop import AgentLoop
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


async def build_core_services(
    context: ApplicationBuildContext,
    interactions: InteractionServices,
) -> CoreServices:
    """Build the agent loop, enterprise audit boundary, MCP and AgentRuntime."""
    approval = interactions.approval_broker
    try:
        loop, subagents = await build_loop(
            context.args,
            context.config,
            log=context.note,
            approver=approval.request if approval is not None else None,
            user_input_port=interactions.input_broker,
            enterprise_policy=context.enterprise_policy,
            principal=context.principal,
        )
    except SandboxError as exc:
        raise BuildStageError(f"Sandbox 配置错误: {exc}") from exc
    except (EnterprisePolicyError, PolicyViolation, AuthError) as exc:
        raise BuildStageError(f"企业策略/SSO 错误: {exc}") from exc
    except ConfigError as exc:
        raise BuildStageError(f"配置错误: {exc}") from exc

    binder_port = loop.runtime_service_binder
    if binder_port is None:
        raise BuildStageError("运行时服务绑定器未初始化")
    binder = cast(RuntimeServiceBinder, binder_port)
    redactor = binder.redactor
    binder.add_secret(getattr(loop.llm, "api_key", None))
    if context.sso_client is not None:
        binder.add_secrets(context.sso_client.redaction_secrets())

    auditor: Optional[ComplianceAuditor] = None
    if context.enterprise_policy.audit and bool(
        context.enterprise_policy.audit.get("enabled", False)
    ):
        try:
            auditor = ComplianceAuditor.from_config(
                context.enterprise_policy.audit,
                workspace=loop.tool_context.workspace_root,
                organization=context.enterprise_policy.organization,
                tenant_id=context.enterprise_policy.organization,
                principal=(
                    context.principal.subject
                    if context.principal is not None else ""
                ),
                policy_version=context.enterprise_policy.policy_version,
                redactor=redactor,
            )
            auditor.attach(loop.bus)
            loop.auditor = auditor
        except AuditError as exc:
            raise BuildStageError(f"企业审计错误: {exc}") from exc

    elicitor = (
        MCPElicitationBridge(
            interactions.input_broker,
            loop.bus.emit,
            redactor=redactor,
        )
        if interactions.input_broker is not None else None
    )
    mcp_egress = context.config.get("mcp_egress")
    mcp_egress = mcp_egress if isinstance(mcp_egress, dict) else {}
    environment_config = context.config.get("environment")
    environment_config = (
        environment_config if isinstance(environment_config, dict) else {})
    egress_proxy_url = str(
        mcp_egress.get("proxy_url")
        or environment_config.get("egress_proxy_url")
        or "")
    egress_allowed_domains = mcp_egress.get("allowed_domains") or ()
    if isinstance(egress_allowed_domains, str):
        egress_allowed_domains = (egress_allowed_domains,)
    supervisor = MCPSupervisor(
        loop.registry,
        log=context.note,
        sampler=build_mcp_sampler(loop.llm),
        roots=build_mcp_roots(loop.tool_context.workspace_root),
        elicitor=elicitor,
        redactor=redactor,
        prompt_surface_registry=loop.prompt_surface_registry,
        prompt_surface_executor=PromptSurfaceExecutor(),
        require_http_egress_proxy=context.enterprise_policy.enabled,
        default_egress_proxy_url=egress_proxy_url,
        default_egress_allowed_domains=egress_allowed_domains,
        require_secret_refs=context.enterprise_policy.enabled,
        call_observer=getattr(loop.llm, "metrics", None),
    )
    loop.mcp_supervisor = cast(MCPServicePort, supervisor)
    composer = RuntimeConfigComposer(loop, context.config)
    if not context.args.no_mcp:
        await supervisor.sync(composer.merged_mcp_config())
        loop.sync_context_attachments(include_mcp=True)
    if context.enterprise_policy.enabled:
        install_enterprise_mcp_gateway(
            loop,
            supervisor,
            context.enterprise_policy,
            audit=(
                ComplianceAuditGatewayAdapter(auditor)
                if auditor is not None else None
            ),
        )
    else:
        install_mcp_gateway(loop, supervisor)

    async def reload_mcp() -> Sequence[str]:
        """Reload layered MCP config, synchronize servers, then refresh prompts."""
        before = {"servers": supervisor.status()}
        candidate = ChangeCandidate(
            change_type=ChangeType.MCP_SERVER,
            target="mcp:reload",
            before=before,
            after={"action": "reload_layered_config"},
            risk=RiskLevel.HIGH,
            affected_artifacts=(
                {"kind": "mcp_catalog"},
                {"kind": "tool_catalog"},
            ),
        )
        admission = DefaultAdmissionGate().admit(
            candidate,
            evaluation=EvaluationReport.from_checks(
                candidate.candidate_id,
                [EvaluationCheck(
                    name="mcp_reload_requested",
                    passed=True,
                    reason="explicit /mcp reload",
                    score=1.0,
                )],
            ),
            approval=ChangeApproval(
                approved=True,
                actor="session-user",
                reason="用户显式执行 /mcp reload",
                scope="mcp-catalog",
            ),
            rollback=RollbackManifest(
                candidate_id=candidate.candidate_id,
                snapshot=before,
                instructions="恢复 before 中的 MCP 配置并重启服务器",
            ),
            governance_decision=governance_for_change(
                candidate, tool_context=loop.tool_context),
        )
        if not admission.admitted:
            context.note(f"[mcp] 热更新未准入: {admission.reason}")
            return ()
        new_bundle = load_config_layers(
            workspace=Path(context.args.workspace),
            explicit_path=context.config_path,
        )
        composer.update(new_bundle.data)
        await supervisor.sync(composer.merged_mcp_config(new_bundle.data))
        restarted = await supervisor.check_and_restart()
        await supervisor.refresh_prompts()
        loop.sync_context_attachments(include_mcp=True)
        refresh = loop.extension_refresh
        if refresh is not None:
            refresh()
        return restarted

    runtime_state_path = (
        loop.services.core.tool_context.workspace_root
        / ".krelcode" / "runtime" / "tasks.json"
    )
    authoritative_query = LocalAuthoritativeQueryRegistry()
    authoritative_query.register(
        "workspace",
        WorkspaceAuthoritativeQuery(
            loop.services.core.tool_context.workspace_root),
    )
    tool_names = tuple(sorted(loop.registry.names()))
    runtime_release = build_runtime_release_manifest(
        code_version=__version__,
        run_mode=context.run_mode.value,
        loop=loop,
        supervisor=supervisor,
        plugin_manager=cast(PluginManager, loop.plugin_manager),
        skill_manager=cast(SkillManager, loop.skill_manager),
        memory_store=cast(MemoryStore, loop.memory_store),
        enterprise_policy=context.enterprise_policy,
        tool_names=tool_names,
        gateway_config=context.config,
    )
    loop.runtime_release = runtime_release
    release_control_store = LocalReleaseControlStore(
        loop.services.core.tool_context.workspace_root
        / ".krelcode" / "releases" / "control.jsonl")
    release_control = ReleaseControlPlane(release_control_store)
    bound_release = next((
        batch for batch in reversed(release_control_store.list_batches())
        if (
            batch.runtime_release_hash == runtime_release.release_hash
            and batch.status in {
                ReleaseBatchStatus.CANARY,
                ReleaseBatchStatus.ACTIVE,
            }
        )
    ), None)
    principal = context.principal
    organization = str(
        getattr(context.enterprise_policy, "organization", "") or "")
    principal_id = str(
        getattr(principal, "subject", "") or "local")
    tenant_id = organization or "local"
    workspace_id = str(
        getattr(context.args, "workspace", "") or "")
    if context.enterprise_policy.enabled:
        try:
            require_enterprise_access_scope(
                tenant_id="" if tenant_id == "local" else tenant_id,
                principal_id=(
                    "" if principal_id == "local" else principal_id),
                workspace_id=workspace_id,
            )
        except StorageScopeError as exc:
            raise BuildStageError(
                f"企业执行上下文缺少明确作用域: {exc}") from exc
    runtime_identity = RuntimeIdentity(
        principal_id=principal_id,
        tenant_id=tenant_id,
        organization_id=organization,
        auth_method=str(
            getattr(principal, "auth_method", "") or "local"),
    )
    harness_release = HarnessReleaseIdentity(
        release_id=runtime_release.release_id,
        release_hash=runtime_release.release_hash,
        prompt_release_id=str(
            runtime_release.prompt_release.get("release_id", "") or ""),
        prompt_release_hash=str(
            runtime_release.prompt_release.get("release_hash", "") or ""),
        agent_definition_id=str(
            runtime_release.agent_definition.get("id", "") or ""),
        policy_version=str(
            runtime_release.policy_version.get("version", "") or ""),
        release_batch_id=(
            bound_release.batch_id if bound_release is not None else ""),
        release_stage=(
            str(getattr(bound_release.stage, "value", bound_release.stage))
            if bound_release is not None else ""),
    )
    sandbox = loop.tool_context.sandbox
    environment_config = context.config.get("environment")
    if not isinstance(environment_config, dict):
        environment_config = {}
    capabilities = getattr(sandbox, "capabilities", None)
    limits = getattr(sandbox, "resource_limits", None)
    sandbox_binding = RuntimeSandboxBinding(
        backend=str(getattr(sandbox, "backend", "static")),
        enabled=loop.tool_context.sandbox_enabled,
        network=bool(getattr(sandbox, "network", False)),
        isolation_level=(
            str(getattr(
                getattr(capabilities, "isolation_level", "static"),
                "value",
                getattr(capabilities, "isolation_level", "static"),
            ))
            if capabilities is not None else "static"),
        cpu_seconds=getattr(limits, "cpu_seconds", None),
        memory_mb=getattr(limits, "memory_mb", None),
        storage_mb=getattr(limits, "storage_mb", None),
        process_limit=getattr(limits, "process_limit", None),
    )
    if sandbox is not None:
        contract_builder = getattr(sandbox, "environment_contract", None)
        environment_contract = (
            contract_builder(loop.tool_context.workspace_root)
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
            environment=environment_contract,
        )
    runtime_config = context.config.get("runtime") or {}
    if not isinstance(runtime_config, dict):
        runtime_config = {}
    retry_attempts = max(1, int(runtime_config.get("retry_attempts", 1) or 1))
    retry_policy = RuntimeRetryPolicy(
        max_attempts=retry_attempts,
        backoff_seconds=float(
            runtime_config.get("retry_backoff_seconds", 0.0) or 0.0),
        retry_on_failure=bool(runtime_config.get("retry_on_failure", False)),
        retry_on_timeout=bool(runtime_config.get("retry_on_timeout", False)),
    )
    inventory = RuntimeResourceInventory(
        shell_jobs=loop.tool_context.shell_jobs,
        subagents=subagents,
        mcp=supervisor,
        browser=loop.browser_runtime,
    )
    input_broker = interactions.input_broker

    def resolve_user_input(
        task_id: str,
        request_id: str,
        content: str,
        action: str,
    ) -> bool:
        del task_id
        if input_broker is None:
            return False
        if action == "cancel":
            return input_broker.cancel_request(request_id)
        return input_broker.resolve(
            content, request_id=request_id).accepted

    runtime = AgentRuntime(
        loop,
        subagents=subagents,
        mcp_supervisor=supervisor,
        mcp_reload=reload_mcp,
        acceptance_evaluator=DefaultAcceptanceEvaluator(),
        control_plane=DefaultControlPlane(),
        task_runtime=LocalTaskRuntime(
            state_path=runtime_state_path,
            state_directory=runtime_state_path.with_suffix(""),
            fence_store=LocalExecutionFenceStore(
                runtime_state_path.with_name("execution-fences.json")),
            authoritative_query=authoritative_query,
            redactor=redactor,
            max_concurrency=max(
                1, int(runtime_config.get("max_concurrency", 2) or 2)),
            max_queue_size=max(
                0, int(runtime_config.get("max_queue_size", 100) or 100)),
            default_timeout_seconds=(
                float(runtime_config["default_timeout_seconds"])
                if runtime_config.get("default_timeout_seconds") is not None
                else None
            ),
            recovery_verifier=SessionTaskRecoveryVerifier(
                loop, resource_verifier=inventory.verify),
        ),
        resource_registry=LocalRuntimeResourceRegistry(),
        strict_application_request=True,
        runtime_identity=runtime_identity,
        harness_release=harness_release,
        retry_policy=retry_policy,
        sandbox_binding=sandbox_binding,
        suspend_checker=lambda _task_id: tuple(
            item for item in inventory.active_ids()
            if item.startswith(("job:", "subagent:"))),
        approval_resolver=(
            (
                lambda task_id, request_id, decision:
                approval.resolve_for(request_id, decision) is not None
            )
            if approval is not None else None
        ),
        user_input_resolver=(
            resolve_user_input
            if input_broker is not None else None
        ),
        approval_case_store=getattr(
            loop.dependencies.policy,
            "approval_case_store",
            None,
        ),
        task_session_bindings=LocalTaskSessionBindingStore(
            runtime_state_path.with_name(
                "task-session-bindings.json"),
        ),
        business_documents=LocalBusinessDocumentStore(
            runtime_state_path.with_name("business-documents.json"),
        ),
        approval_consumption_store=getattr(
            loop.dependencies.policy,
            "approval_consumption_store",
            None,
        ),
        release_control=release_control,
        release_control_store=release_control_store,
    )
    if runtime.task_runtime is None:
        raise BuildStageError("AgentRuntime 未配置 task runtime")
    continuation = SessionContinuationAdapter(
        cast(CheckpointLoopPort, loop),
        task_runtime=runtime.task_runtime,
        active_resource_provider=inventory.active_ids,
    )
    runtime.set_continuation(continuation)
    agent_gateway = install_agent_gateway(
        loop,
        runtime.task_runtime,
        identity=runtime_identity,
        harness_release=harness_release,
        retry_policy=retry_policy,
        sandbox_binding=sandbox_binding,
        quota=configured_agent_gateway_quota(
            enterprise_enabled=context.enterprise_policy.enabled),
        release_control=release_control,
        enterprise_mode=context.enterprise_policy.enabled,
    )
    runtime.release_rollback = ReleaseRollbackOrchestrator(
        release_control,
        agent_gateway,
    )
    observability: Optional[ObservabilitySink] = None
    options = ObservabilityOptions.from_args_and_config(
        context.args, context.config)
    if options.enabled:
        experiment = context.experiment
        provider_name = str(
            getattr(loop.llm, "name", type(loop.llm).__name__))
        model_name = str(getattr(loop.llm, "model", "") or "")
        run_id = (
            f"{int(time.time())}-{uuid.uuid4().hex[:12]}"
        )
        manifest = RunManifest(
            run_id=run_id,
            started_at=time.time(),
            workspace_root=str(loop.tool_context.workspace_root.resolve()),
            code_version=__version__,
            provider=provider_name,
            model=model_name,
            run_mode=context.run_mode.value,
            permission_mode=loop.tool_context.runtime.permission_mode.value,
            config_hash=stable_hash(context.config),
            tool_catalog_hash=stable_hash(tool_names),
            tool_names=tool_names,
            experiment_id=experiment.profile.id if experiment else "",
            experiment_name=experiment.profile.name if experiment else "",
            experiment_hash=(
                experiment.profile_hash if experiment is not None else ""),
            experiment_knobs=(
                dict(experiment.profile.knobs)
                if experiment is not None else {}),
            runtime_release=runtime_release,
            traceparent=os.environ.get("TRACEPARENT", ""),
            trace_state=_trace_state_env(os.environ.get("TRACESTATE", "")),
            metadata={
                "experiment_warnings": list(experiment.warnings)
                if experiment is not None else [],
            },
        )
        setattr(
            loop,
            "observability_trace_context",
            TraceContext.from_traceparent(
                manifest.traceparent,
                trace_state=manifest.trace_state,
            ),
        )
        observability = ObservabilitySink(
            loop.tool_context.workspace_root,
            manifest,
            redactor,
            queue_size=options.queue_size,
            max_string_chars=options.max_string_chars,
            max_collection_items=options.max_collection_items,
            include_text_previews=options.include_text_previews,
            capture_policy=options.capture_policy,
            retention_policy=options.retention_policy(),
            on_drop=context.note,
            metric_exporter=InMemoryMetricExporter(),
        )
        await observability.start()
        observability.attach(loop.bus)
    webui_options = WebUIOptions.from_args_and_config(
        context.args,
        context.config,
        interactive=(
            context.run_mode is RunMode.REPL and sys.stdin.isatty()
        ),
    )
    webui = (
        WebUIService(
            loop.tool_context.workspace_root,
            webui_options,
            note=context.note,
            audit_path=(
                auditor.path
                if auditor is not None and auditor.enabled
                else None
            ),
        )
        if webui_options.enabled else None
    )
    skill_manager = cast(SkillManager, loop.skill_manager)
    definitions = loop.agent_definitions

    def capability_skills() -> Sequence[object]:
        return tuple(skill_manager.list())

    def capability_agents() -> Sequence[object]:
        return tuple(definitions.list()) if definitions is not None else ()

    capability_registry = CapabilityRegistry(
        tools=loop.registry,
        mcp_servers=supervisor.status,
        skills=capability_skills,
        agent_definitions=capability_agents,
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
        log=context.note,
    )
    environment_runtime.storage_lifecycle_registry = (
        storage_lifecycle_registry)
    environment_runtime.storage_lifecycle_metrics_store = (
        storage_lifecycle_metrics_store)
    runtime.environment_runtime = environment_runtime
    credential_broker = LocalCredentialBroker(
        lambda reference, _request: os.environ.get(
            reference.reference, ""))
    egress_proxy = (
        LocalEgressProxyBroker(
            str(environment_config["egress_proxy_url"]),
            strict=context.enterprise_policy.enabled,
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
        if context.enterprise_policy.enabled else None
    )
    loop.services.core.tool_context.services = replace(
        loop.services.core.tool_context.services,
        credentials=credential_broker,
        agent_identity_registry=agent_identity_registry,
        outbound_data_guard=RuleBasedOutboundDataGuard(
            forbidden_fragments=redactor.secrets,
        ),
    )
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
            loop.tool_context.workspace_root
            / ".krelcode" / "environments" / "lifecycle.jsonl"),
        EnvironmentBusEventSink(loop.services.core.bus),
    ))
    workspace_fencing_metrics_store = LocalWorkspaceFencingMetricsStore(
        loop.tool_context.workspace_root
        / ".krelcode" / "workspaces" / "fencing-metrics.jsonl"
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
        loop.tool_context.workspace_root
        / ".krelcode" / "artifacts",
        metrics_store=workspace_fencing_metrics_store,
        lifecycle_metrics_store=storage_lifecycle_metrics_store,
        lifecycle_registry=storage_lifecycle_registry,
        require_scope=context.enterprise_policy.enabled,
    )
    environment_lifecycle = EnvironmentLifecycleDriver(
        environment_runtime,
        artifact_store=artifact_store,
        evidence_store=LocalEvidenceStore(
            loop.tool_context.workspace_root
            / ".krelcode" / "evidence",
            lifecycle_registry=storage_lifecycle_registry,
            lifecycle_metrics_store=storage_lifecycle_metrics_store,
            require_scope=context.enterprise_policy.enabled,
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
            1.0, float(environment_config.get(
                "reaper_interval_seconds", 30.0))),
        log=context.note,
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
    runtime.environment_lifecycle = environment_lifecycle
    runtime.environment_pool = environment_pool
    runtime.environment_reaper = environment_reaper
    environment_template_registry = LocalEnvironmentTemplateRegistry(
        loop.tool_context.workspace_root
        / ".krelcode" / "environments" / "templates.json"
    )
    runtime.environment_template_registry = environment_template_registry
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
    runtime.workspace_store = LocalPartitionedProjectWorkspaceStore(
        workspace_index.parent,
        metrics_store=workspace_fencing_metrics_store,
        require_fence=True,
    )
    runtime.workspace_store.import_legacy_index(workspace_index)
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
        runtime.workspace_store,
        metrics_store=workspace_fencing_metrics_store,
    )
    runtime.data_plane_port = LocalDataPlaneCatalog(
        loop.tool_context.workspace_root
        / ".krelcode" / "data-plane" / "resources.json",
        lifecycle_registry=storage_lifecycle_registry,
        metrics_store=storage_lifecycle_metrics_store,
    )
    state_object_catalog = LocalStateObjectCatalog(
        loop.tool_context.workspace_root
        / ".krelcode" / "state-objects" / "catalog.json",
        require_scope=context.enterprise_policy.enabled,
    )
    runtime.cost_ledger = LocalCostLedger(
        loop.tool_context.workspace_root
        / ".krelcode" / "cost-ledger.jsonl",
        catalog=state_object_catalog,
    )
    runtime.task_cost_ledger = LocalTaskCostLedger(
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
        tenant_id=str(getattr(
            getattr(loop.tool_context.runtime, "capability_grant", None),
            "tenant_id", "") or ""),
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
    loop.services.core.registry.register(AssetCatalogTool(
        state_object_catalog,
        lifecycle_planner=LocalCatalogLifecyclePlanner(state_object_catalog),
    ))
    state_pointer_store = LocalPartitionedStatePointerStore(
        runtime_state_path.with_suffix("")
    )
    runtime.derived_index_store = LocalDerivedIndexStore(
        loop.tool_context.workspace_root
        / ".krelcode" / "state-objects" / "derived-indexes.json",
        state_object_catalog=state_object_catalog,
    )
    runtime.object_reference_registry = LocalObjectReferenceRegistry(
        loop.tool_context.workspace_root
        / ".krelcode" / "state-objects" / "references.json"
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
            loop.tool_context.workspace_root
            / ".krelcode" / "state-objects" / "recovery-bundles"
        ),
    )
    setattr(
        runtime.task_runtime,
        "checkpoint_metrics_store",
        LocalCheckpointMetricsStore(
            loop.tool_context.workspace_root
            / ".krelcode" / "state-objects"
            / "checkpoint-metrics.jsonl"
        ),
    )
    runtime.durable_execution_metrics_store = (
        LocalDurableExecutionMetricsStore(
            loop.tool_context.workspace_root
            / ".krelcode" / "state-objects"
            / "durable-execution-metrics.jsonl"
        )
    )
    setattr(
        runtime.task_runtime,
        "object_reference_registry",
        runtime.object_reference_registry,
    )
    setattr(runtime.task_runtime, "state_pointer_store", state_pointer_store)
    setattr(
        runtime.task_runtime,
        "commit_coordinator",
        DurableCrossStoreCommitCoordinator(
            LocalDurableCommitStore(
                runtime_state_path.with_name("durable-commits.json"),
            ),
            owner=cast(LocalTaskRuntime, runtime.task_runtime).owner,
        ),
    )
    setattr(
        runtime.task_runtime,
        "session_commit_store",
        LocalSessionCommitStore(
            runtime_state_path.with_name("session-commits.json"),
        ),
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
                    runtime.project_semantic_graph),
            )
    shared_cache_config = context.config.get("shared_cache") or {}
    if not isinstance(shared_cache_config, dict):
        shared_cache_config = {}
    runtime.shared_workspace_cache = LocalWorkspaceSharedCache(
        loop.tool_context.workspace_root
        / ".krelcode" / "shared-cache",
        max_bytes=int(shared_cache_config.get("max_bytes", 0) or 0),
        tenant_quota_bytes=int(
            shared_cache_config.get("tenant_quota_bytes", 0) or 0),
        metrics_store=storage_lifecycle_metrics_store,
        lifecycle_registry=storage_lifecycle_registry,
        state_object_catalog=state_object_catalog,
        require_scope=context.enterprise_policy.enabled,
    )
    runtime.shared_workspace_cache.register_catalog_entries()
    if workspace_provisioner is not None:
        workspace_provisioner.shared_cache = (
            runtime.shared_workspace_cache)
    workspace_storage_config = (
        context.config.get("workspace_storage") or {})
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
    environment_pool.workspace_store = runtime.workspace_store
    environment_pool.require_workspace_ownership = True
    environment_pool.dependency_delta_store = LocalDependencyDeltaStore(
        loop.tool_context.workspace_root
        / ".krelcode" / "environments" / "dependency-deltas.jsonl"
    )
    environment_api = LocalEnvironmentApi(
        pool=environment_pool,
        template_registry=environment_template_registry,
        workspace_store=runtime.workspace_store,
        workspace_fence_validator=LocalWorkspaceFenceValidator(
            runtime.workspace_store,
            execution_fence_validator=getattr(
                runtime.task_runtime, "validate_execution_fence", None),
            task_state_lookup=getattr(
                runtime.task_runtime, "inspect", None),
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
        context.note(
            f"[environment] HTTP gateway: {http_gateway.base_url}")
    runtime.affinity_store = LocalSessionAffinityStore(
        loop.tool_context.workspace_root
        / ".krelcode" / "workspaces" / "sessions.json"
    )
    agent_gateway.bind_affinity_store(runtime.affinity_store)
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
    wait_executor = runtime.configure_wait_control(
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
            strict=context.enterprise_policy.enabled,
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
                runtime.shared_workspace_cache, "delete_entry", None)
            return bool(delete(
                str(getattr(record, "object_id", "") or ""))
                if callable(delete) else False)
        return True

    def resource_lifecycle_handler(
        record: object,
        action: StorageLifecycleAction,
    ) -> bool:
        if action is StorageLifecycleAction.DELETE:
            delete = getattr(runtime.data_plane_port, "delete", None)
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
            runtime.object_reference_registry,
            "strong_reference_count",
            None,
        ),
        cost_ledger=runtime.cost_ledger,
    )
    runtime.storage_lifecycle_registry = storage_lifecycle_registry
    runtime.storage_lifecycle_reaper = storage_lifecycle_reaper
    runtime.storage_lifecycle_metrics_store = (
        storage_lifecycle_metrics_store)
    workspace_retention_reaper = WorkspaceRetentionReaper(
        runtime.workspace_store,
        interval_seconds=3600.0,
        log=context.note,
        wait_store=wait_store,
        wake_inbox=wake_inbox,
        environment_pool=environment_pool,
        storage_lifecycle_reaper=storage_lifecycle_reaper,
    )
    runtime.workspace_retention_reaper = workspace_retention_reaper
    runtime.workspace_mount_port = LocalWorkspaceMountAdapter()

    async def close_environment_runtime() -> None:
        if http_gateway is not None:
            http_gateway.stop()
        await wait_executor.stop()
        await storage_lifecycle_reaper.stop()
        await workspace_retention_reaper.stop()
        await environment_reaper.stop()
        await environment_pool.close()

    runtime.resource_registry.register(RuntimeResourceAdapter(
        "environment_pool",
        close_environment_runtime,
    ))
    await environment_reaper.start()
    await storage_lifecycle_reaper.start()
    await workspace_retention_reaper.start()
    await wait_executor.start()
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
    )


def _trace_state_env(value: str) -> dict[str, str]:
    output: dict[str, str] = {}
    for item in str(value or "").split(","):
        key, separator, state = item.partition("=")
        if separator and key.strip():
            output[key.strip()] = state.strip()
    return output


__all__ = ["CoreServices", "build_core_services"]
