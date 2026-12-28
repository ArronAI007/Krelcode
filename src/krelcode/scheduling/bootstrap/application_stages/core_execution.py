"""Task runtime, identity and release wiring for the core bootstrap stage."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Mapping, Optional, cast

from krelcode import __version__
from krelcode.decision.agent.context.context_checkpoint_ports import CheckpointLoopPort
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.query_executor import LoopTurnExecutor
from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.decision.application.acceptance import DefaultAcceptanceEvaluator
from krelcode.contracts.identity import HarnessReleaseIdentity, RuntimeIdentity, RuntimeSandboxBinding
from krelcode.contracts.release_lifecycle import ReleaseBatchStatus
from krelcode.contracts.runtime_release import RuntimeReleaseManifest
from krelcode.contracts.plan_control import PlanControl
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.runtime_task import RuntimeRetryPolicy, RuntimeTask, TaskSubmission
from krelcode.contracts.safety import SandboxPort
from krelcode.contracts.storage_scope import StorageScopeError, require_enterprise_access_scope
from krelcode.core.layout import WorkspaceLayout
from krelcode.core.redact import SecretRedactor
from krelcode.scheduling.gateway.agent import AgentGateway
from krelcode.decision.governance.control_plane import DefaultControlPlane
from krelcode.decision.governance.release_control import ReleaseControlPlane
from krelcode.decision.governance.release_rollback import ReleaseRollbackOrchestrator
from krelcode.execution.plugins import PluginManager
from krelcode.scheduling.runtime.environment import build_task_environment_contract
from krelcode.scheduling.runtime.execution.external_state import LocalAuthoritativeQueryRegistry, WorkspaceAuthoritativeQuery
from krelcode.scheduling.runtime.execution.resources import LocalRuntimeResourceRegistry
from krelcode.scheduling.runtime.execution.task_runtime import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.schedule_lease_store import LocalScheduleLeaseStore
from krelcode.scheduling.runtime.execution.schedule_scheduler import LocalScheduleScheduler
from krelcode.scheduling.runtime.execution.schedule_store import LocalScheduleStore
from krelcode.scheduling.runtime.execution.resources import RuntimeResourceAdapter
from krelcode.scheduling.runtime.execution.workflow_runner import LocalWorkflowNodeExecutionStore, LocalWorkflowRunner, TemplateWorkflowSubmissionFactory, WaitStoreWorkflowWaitResolver
from krelcode.state.storage.workflow_checkpoint_store import LocalWorkflowCheckpointBindingStore
from krelcode.state.session.continuation import SessionContinuationAdapter
from krelcode.state.session.memory import MemoryStore
from krelcode.state.session.recovery_resources import RuntimeResourceInventory
from krelcode.state.session.task_recovery import SessionTaskRecoveryVerifier
from krelcode.execution.skills import SkillManager
from krelcode.state.storage.business_document_store import LocalBusinessDocumentStore
from krelcode.state.storage.execution_fence_store import LocalExecutionFenceStore
from krelcode.state.storage.release_lifecycle import LocalReleaseControlStore
from krelcode.state.storage.task_session_binding_store import LocalTaskSessionBindingStore
from ..composition import (
    build_runtime_release_manifest,
    configured_agent_gateway_quota,
    install_agent_gateway,
)
from ..composition.model_switcher import SubagentManagerPort
from ..composition.orchestration_limits import (
    build_class_limits,
    wire_orchestration,
)
from .context import ApplicationBuildContext, BuildStageError
from .core_mcp import CoreMCPRuntime
from .interactions import InteractionServices
from .task_state_guard import open_task_runtime


def wire_schedule_scheduler(
    runtime: AgentRuntime,
    task_runtime: object,
    workspace_root: Path,
) -> Optional[Callable[[], Mapping[str, object]]]:
    """若工作区已有 schedule 定义则后台运行调度器，返回快照投影 provider。"""
    layout = WorkspaceLayout.for_workspace(workspace_root)
    store = LocalScheduleStore(layout.schedule_definitions)
    definitions = store.list_definitions()
    if not definitions:
        return None
    executors = {
        definition.schedule_id: LoopTurnExecutor(
            runtime.turn_host,
            session_id="schedule:" + definition.schedule_id,
        )
        for definition in definitions
    }
    scheduler = LocalScheduleScheduler(
        task_runtime,  # type: ignore[arg-type]
        store,
        executors,
        lease_store=LocalScheduleLeaseStore(layout.schedule_leases),
    )
    stop_event = asyncio.Event()
    task = asyncio.create_task(scheduler.run(stop_event, interval_seconds=5.0))

    async def _close() -> None:
        stop_event.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    runtime.resource_registry.register(
        RuntimeResourceAdapter("schedules", _close))

    def _metrics() -> Mapping[str, object]:
        current = store.list_definitions()
        pending = 0
        for definition in current:
            for occurrence in store.list_occurrences(definition.schedule_id):
                raw = getattr(occurrence, "status", "")
                if str(getattr(raw, "value", raw)) == "pending":
                    pending += 1
        return {
            "definitions": len(current),
            "enabled": sum(1 for item in current if item.enabled),
            "pending_occurrences": pending,
            "running": not task.done(),
        }

    return _metrics


class _SerializedTurnExecutor(RuntimeTaskExecutorPort):
    """Run one workflow node turn at a time on the shared harness turn host."""

    def __init__(
        self,
        inner: RuntimeTaskExecutorPort,
        lock: asyncio.Lock,
    ) -> None:
        self._inner = inner
        self._lock = lock

    async def execute(self, task: RuntimeTask) -> str:
        async with self._lock:
            return await self._inner.execute(task)


class _FailingNodeExecutor(RuntimeTaskExecutorPort):
    """显式失败执行器（isolated 节点缺少 subagent manager 时 fail-closed）。"""

    def __init__(self, message: str) -> None:
        self._message = message

    async def execute(self, task: RuntimeTask) -> str:
        raise RuntimeError(self._message)


class _SubagentNodeExecutor(RuntimeTaskExecutorPort):
    """Parallel-group node executor: isolated inline subagent turn (no shared loop)."""

    def __init__(self, manager: object, definition: str = "general-purpose") -> None:
        self._manager = manager
        self._definition = definition

    async def execute(self, task: RuntimeTask) -> str:
        spawn = getattr(self._manager, "spawn", None)
        wait = getattr(self._manager, "wait", None)
        if not callable(spawn) or not callable(wait):
            raise RuntimeError("subagent manager 不可用于并行节点")
        handle = await spawn(
            task.message, definition=self._definition, inline=True)
        resolved = await wait(str(handle.id), timeout=None)
        error = getattr(resolved, "error", None)
        if error:
            raise RuntimeError(str(error))
        return str(getattr(resolved, "result", "") or "")


class LocalPlanWorkflowDispatcher:
    """Explicit PlanControl -> LocalWorkflowRunner dispatch (bootstrap-owned)."""

    def __init__(
        self,
        *,
        runtime_port: object,
        turn_host: object,
        node_store: LocalWorkflowNodeExecutionStore,
        binding_store: LocalWorkflowCheckpointBindingStore,
        wait_store: object | None = None,
        session_id_provider: Callable[[], str] = lambda: "",
        subagents: object | None = None,
    ) -> None:
        self._runtime = runtime_port
        self._turn_host = turn_host
        self._node_store = node_store
        self._binding_store = binding_store
        self._wait_store = wait_store
        self._session_id_provider = session_id_provider
        self._subagents = subagents
        self._lock = asyncio.Lock()

    async def dispatch(
        self,
        control: PlanControl,
        *,
        template: TaskSubmission | None = None,
    ) -> PlanControl:
        if template is None:
            raise RuntimeError("dispatch_plan_workflow 需要 template submission")
        run_id = str(
            control.metadata.get("plan_id") or control.revision.revision_id)
        executors: dict[str, RuntimeTaskExecutorPort] = {}
        for node in control.nodes:
            definition = str(node.metadata.get("definition") or "").strip()
            owner = str(getattr(node, "owner", "") or "").strip()
            if not definition and owner.lower().startswith("subagent:"):
                definition = owner.split(":", 1)[1].strip()
            isolated_requested = (
                str(getattr(node, "context_isolation", "inherit")) == "isolated")
            if self._subagents is not None and (
                node.parallel_group or definition or isolated_requested
            ):
                executors[node.id] = _SubagentNodeExecutor(
                    self._subagents, definition or "general-purpose")
                continue
            if isolated_requested:
                executors[node.id] = _FailingNodeExecutor(
                    "节点要求 context_isolation=isolated，但未注入 subagent")
                continue
            inner = LoopTurnExecutor(
                self._turn_host,  # type: ignore[arg-type]
                session_id=self._session_id_provider(),
            )
            executors[node.id] = _SerializedTurnExecutor(inner, self._lock)
        resolver = (
            WaitStoreWorkflowWaitResolver(self._wait_store)
            if self._wait_store is not None else None)
        runner = LocalWorkflowRunner(
            self._runtime,  # type: ignore[arg-type]
            run_id=run_id,
            binding_store=self._binding_store,
            execution_store=self._node_store,
            submission_factory=TemplateWorkflowSubmissionFactory(template),
            executors=executors,
            wait_resolver=resolver,
        )
        cycle = await runner.run_once(control)
        return cycle.plan


def wire_plan_workflow_driver(
    runtime: AgentRuntime,
    task_runtime: object,
    workspace_root: Path,
    *,
    subagents: object | None = None,
) -> LocalPlanWorkflowDispatcher:
    """把显式 workflow 调度器注入 AgentRuntime（单飞/串行节点 turn）。"""
    layout = WorkspaceLayout.for_workspace(workspace_root)
    dispatcher = LocalPlanWorkflowDispatcher(
        runtime_port=task_runtime,
        turn_host=runtime.turn_host,
        node_store=LocalWorkflowNodeExecutionStore(layout.workflow_nodes),
        binding_store=LocalWorkflowCheckpointBindingStore(
            layout.workflow_checkpoint_bindings),
        wait_store=getattr(task_runtime, "wait_store", None),
        session_id_provider=lambda: getattr(runtime, "_session_id", "") or "",
        subagents=subagents,
    )
    runtime.plan_workflow = dispatcher
    return dispatcher


@dataclass(frozen=True)
class CoreExecutionRuntime:
    runtime: AgentRuntime
    agent_gateway: AgentGateway
    runtime_release: RuntimeReleaseManifest
    tool_names: tuple[str, ...]
    sandbox: Optional[SandboxPort]


async def build_core_execution(
    context: ApplicationBuildContext,
    loop: AgentLoop,
    subagents: SubagentManagerPort,
    mcp: CoreMCPRuntime,
    interactions: InteractionServices,
    *,
    layout: WorkspaceLayout,
    redactor: SecretRedactor,
    environment_config: Mapping[str, object],
) -> CoreExecutionRuntime:
    """Build the release identity, task runtime and agent gateway."""
    runtime_state_path = layout.runtime_tasks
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
        supervisor=mcp.supervisor,
        plugin_manager=cast(PluginManager, loop.plugin_manager),
        skill_manager=cast(SkillManager, loop.skill_manager),
        memory_store=cast(MemoryStore, loop.memory_store),
        enterprise_policy=context.enterprise_policy,
        tool_names=tool_names,
        gateway_config=context.config,
    )
    loop.runtime_release = runtime_release
    release_control_store = LocalReleaseControlStore(layout.release_control)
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
    principal_id = str(getattr(principal, "subject", "") or "local")
    tenant_id = organization or "local"
    workspace_id = str(getattr(context.args, "workspace", "") or "")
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
        auth_method=str(getattr(principal, "auth_method", "") or "local"),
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
    runtime_settings = context.settings.runtime
    retry_policy = RuntimeRetryPolicy(
        max_attempts=runtime_settings.retry_attempts,
        backoff_seconds=runtime_settings.retry_backoff_seconds,
        retry_on_failure=runtime_settings.retry_on_failure,
        retry_on_timeout=runtime_settings.retry_on_timeout,
    )
    inventory = RuntimeResourceInventory(
        shell_jobs=loop.tool_context.shell_jobs,
        subagents=subagents,
        mcp=mcp.supervisor,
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

    state_directory = runtime_state_path.with_suffix("")
    task_runtime = open_task_runtime(
        state_directory=state_directory,
        factory=lambda: LocalTaskRuntime(
            state_path=runtime_state_path,
            state_directory=state_directory,
            fence_store=LocalExecutionFenceStore(
                runtime_state_path.with_name("execution-fences.json")),
            authoritative_query=authoritative_query,
            redactor=redactor,
            max_concurrency=runtime_settings.max_concurrency,
            max_queue_size=runtime_settings.max_queue_size,
            class_limits=build_class_limits(
                max_concurrency=runtime_settings.max_concurrency,
                max_subagents=runtime_settings.max_subagents,
                max_orchestration_concurrency=(
                    runtime_settings.max_orchestration_concurrency),
            ),
            durability_profile=runtime_settings.durability_profile,
            default_timeout_seconds=(
                runtime_settings.default_timeout_seconds or None),
            recovery_verifier=SessionTaskRecoveryVerifier(
                loop, resource_verifier=inventory.verify),
        ),
    )
    wire_orchestration(
        context=context,
        subagents=subagents,
        task_runtime=task_runtime,
        max_concurrency=runtime_settings.max_concurrency,
        max_orchestration_concurrency=(
            runtime_settings.max_orchestration_concurrency),
    )
    approval = interactions.approval_broker
    runtime = AgentRuntime(
        loop,
        subagents=subagents,
        mcp_supervisor=mcp.supervisor,
        mcp_reload=mcp.reload,
        acceptance_evaluator=DefaultAcceptanceEvaluator(),
        control_plane=DefaultControlPlane(),
        task_runtime=task_runtime,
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
            runtime_state_path.with_name("task-session-bindings.json"),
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
            enterprise_enabled=context.enterprise_policy.enabled,
            quota=loop.services.core.gateway_quota),
        release_control=release_control,
        enterprise_mode=context.enterprise_policy.enabled,
    )
    runtime.release_rollback = ReleaseRollbackOrchestrator(
        release_control,
        agent_gateway,
    )
    wire_plan_workflow_driver(
        runtime, task_runtime, loop.tool_context.workspace_root,
        subagents=subagents)
    loop.services.core.schedule_metrics_provider = wire_schedule_scheduler(
        runtime, task_runtime, loop.tool_context.workspace_root)
    return CoreExecutionRuntime(
        runtime=runtime,
        agent_gateway=agent_gateway,
        runtime_release=runtime_release,
        tool_names=tool_names,
        sandbox=sandbox,
    )


__all__ = ["CoreExecutionRuntime", "build_core_execution"]
