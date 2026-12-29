"""Adapters from the semantic AgentLoop to runtime-facing ports."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Awaitable, Callable, Mapping, Optional, Sequence, cast

from krelcode.contracts.acceptance import AcceptanceEvaluatorPort
from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.agent import AgentContract
from krelcode.contracts.governance import ControlPlanePort
from krelcode.contracts.plan_control import PlanControl
from krelcode.contracts.identity import HarnessReleaseIdentity, RuntimeIdentity, RuntimeSandboxBinding
from krelcode.contracts.runtime_ports import HarnessTurnControlPort, RuntimeResourcePort, RuntimeResourceRegistryPort, RuntimeSnapshot
from krelcode.contracts.gateway_routing_policy import RoutingTaskState
from krelcode.contracts.evidence_lifecycle import (
    AcceptanceEvidenceProjectionPort,
    EvidenceLifecycleStorePort,
)
from krelcode.contracts.model_phase import ModelPhaseRecord
from krelcode.contracts.tool_invocation import ModelToolDispatch
from krelcode.contracts.environment import (
    EnvironmentCapabilities,
    EnvironmentContract,
    EnvironmentInstance,
    EnvironmentKind,
)
from krelcode.contracts.environment_derivation import evaluate_environment_contract
from krelcode.core.events import EventBus
from krelcode.core.messages import ImageRef, SteeringInput, ToolCall
from krelcode.core.resource_close import close_resources
from krelcode.contracts.tool_execution import ToolExecutionResult
from krelcode.decision.agent.turn.entry.loop import AgentLoop


class AgentLoopTurnAdapter(HarnessTurnControlPort):
    """Expose only the semantic controls required by AgentRuntime."""

    def __init__(self, loop: AgentLoop) -> None:
        self._loop = loop
        self._base_tool_context = loop.services.core.tool_context

    @property
    def loop(self) -> AgentLoop:
        """Legacy access for session command adapters during migration."""
        return self._loop

    @property
    def bus(self) -> EventBus:
        return self._loop.services.core.bus

    @property
    def workspace_root(self) -> Path:
        return self._loop.services.core.tool_context.workspace_root

    @property
    def tool_names(self) -> Sequence[str]:
        return tuple(self._loop.services.core.registry.names())

    @property
    def shell_jobs(self) -> object | None:
        return getattr(self._loop.services.core.tool_context, "shell_jobs", None)

    @property
    def current_action_id(self) -> str:
        return self._loop.current_action_id

    def bind_session(self, session_id: Optional[str]) -> None:
        runtime = replace(
            self._loop.services.core.tool_context.runtime,
            session_id=session_id,
        )
        self._loop.services.core.tool_context.runtime = runtime

    def bind_call_context(
        self,
        call_id: str,
        *,
        task_id: str = "",
        business_task_id: str = "",
        runtime_execution_id: str = "",
        parent_task_id: str = "",
        priority: str = "",
        scheduling_class: str = "",
        idempotency_key: str = "",
    ) -> None:
        self._loop.bind_call_context(
            call_id,
            task_id=task_id,
            business_task_id=business_task_id,
            runtime_execution_id=runtime_execution_id,
            parent_task_id=parent_task_id,
            priority=priority,
            scheduling_class=scheduling_class,
            idempotency_key=idempotency_key,
        )

    def bind_runtime_identity(self, identity: RuntimeIdentity) -> None:
        principal = _RuntimePrincipal(identity)
        self._loop.services.core.tool_context.principal = principal

    def bind_environment(
        self,
        environment: Optional[EnvironmentInstance],
    ) -> None:
        mcp_supervisor = getattr(self._loop, "mcp_supervisor", None)
        rebind_roots = getattr(mcp_supervisor, "rebind_roots", None)
        if environment is None:
            current = self._loop.tool_context
            self._base_tool_context = replace(
                self._base_tool_context,
                plan_control=current.plan_control,
                plan_control_mode=current.plan_control_mode,
            )
            self._loop.tool_context = self._base_tool_context
            if callable(rebind_roots):
                rebind_roots(self._base_tool_context.workspace_root)
            return
        raw_contract = environment.metadata.get("environment_contract")
        contract = (
            EnvironmentContract.from_mapping(raw_contract)
            if isinstance(raw_contract, Mapping) else None
        )
        current = self._loop.tool_context
        self._base_tool_context = replace(
            self._base_tool_context,
            plan_control=current.plan_control,
            plan_control_mode=current.plan_control_mode,
        )
        rebound_sandbox = self._base_tool_context.sandbox
        rebind = getattr(rebound_sandbox, "rebind", None)
        if callable(rebind):
            rebound_sandbox = rebind(Path(environment.workspace_root))
        self._loop.tool_context = replace(
            self._base_tool_context,
            workspace_root=Path(environment.workspace_root),
            sandbox=rebound_sandbox,
            environment=contract,
            environment_id=environment.instance_id,
        )
        if callable(rebind_roots):
            rebind_roots(Path(environment.workspace_root))
        sync_context = getattr(self._loop, "sync_context_attachments", None)
        if callable(sync_context):
            sync_context(include_mcp=True)

    def set_acceptance_evaluator(
        self,
        evaluator: object | None,
    ) -> None:
        self._loop.acceptance_evaluator = cast(
            Optional[AcceptanceEvaluatorPort], evaluator)

    def set_verification_ports(
        self,
        ports: object | None,
    ) -> None:
        self._loop.verification_ports = dict(
            ports if isinstance(ports, Mapping) else {})

    def plan_control(self) -> "PlanControl | None":
        current = self._loop.services.core.tool_context.plan_control
        if current is not None:
            return current
        return self._loop._turn_tool_context.plan_control

    def store_plan_control(self, control: "PlanControl") -> None:
        base = replace(
            self._base_tool_context,
            plan_control=control,
            plan_control_mode=control.mode,
        )
        self._base_tool_context = base
        self._loop.tool_context = base
        self._loop._turn_tool_context = replace(
            self._loop._turn_tool_context,
            plan_control=control,
            plan_control_mode=control.mode,
        )

    def validate_harness_release(
        self,
        release: HarnessReleaseIdentity,
    ) -> None:
        resolution = self._loop.prompt_profile_resolution
        actual_id = str(getattr(resolution, "release_id", "") or "")
        actual_hash = str(getattr(resolution, "release_hash", "") or "")
        if (
            release.prompt_release_id
            and actual_id
            and release.prompt_release_id != actual_id
        ):
            raise RuntimeError(
                "Runtime Prompt release 与当前 Harness 不一致")
        if (
            release.prompt_release_hash
            and actual_hash
            and release.prompt_release_hash != actual_hash
        ):
            raise RuntimeError(
                "Runtime Prompt release hash 与当前 Harness 不一致")

    def set_control_plane(self, control_plane: object | None) -> None:
        resolved = cast(Optional[ControlPlanePort], control_plane)
        self._loop.services.core.control_plane = resolved
        self._loop.dependencies.control_plane = resolved

    def set_runtime_snapshot_provider(
        self,
        provider: Optional[Callable[[RuntimeSnapshot], RuntimeSnapshot]],
    ) -> None:
        self._loop.runtime_snapshot_provider = provider

    def restore_model_routing_state(
        self,
        state: RoutingTaskState | Mapping[str, object],
    ) -> None:
        self._loop.restore_model_routing_state(state)

    def set_routing_state_sink(
        self,
        sink: Optional[Callable[[RoutingTaskState], object]],
    ) -> None:
        self._loop.set_routing_state_sink(
            cast(
                Optional[Callable[[RoutingTaskState], Awaitable[None]]],
                sink,
            )
        )

    def set_model_phase_recorder(
        self,
        recorder: Optional[
            Callable[[ModelPhaseRecord], Awaitable[None]]
        ],
    ) -> None:
        self._loop.set_model_phase_recorder(recorder)

    def set_durable_operation_recorder(
        self,
        recorder: Optional[
            Callable[[object, object], Awaitable[None]]
        ],
    ) -> None:
        self._loop.set_durable_operation_recorder(recorder)

    def set_tool_invocation_result_recorder(
        self,
        recorder: Optional[
            Callable[
                [ToolCall, ToolExecutionResult],
                Awaitable[None],
            ]
        ],
    ) -> None:
        self._loop.set_tool_invocation_result_recorder(recorder)

    def set_pending_tool_dispatch_loader(
        self,
        loader: Optional[
            Callable[[int], Awaitable[ModelToolDispatch | None]]
        ],
    ) -> None:
        self._loop.set_pending_tool_dispatch_loader(loader)

    def set_acceptance_evidence_projection(
        self,
        projection: object | None,
    ) -> None:
        self._loop.acceptance_evidence_projection = cast(
            Optional[AcceptanceEvidenceProjectionPort], projection)

    def set_evidence_lifecycle_store(self, store: object | None) -> None:
        self._loop.evidence_lifecycle_store = cast(
            EvidenceLifecycleStorePort | None, store)

    def validate_sandbox_binding(
        self,
        binding: RuntimeSandboxBinding,
        environment: Optional[EnvironmentInstance] = None,
    ) -> None:
        sandbox = self._loop.services.core.tool_context.sandbox
        enabled = self._loop.services.core.tool_context.sandbox_enabled
        if binding.enabled and sandbox is None and enabled:
            raise RuntimeError("Runtime 要求 Sandbox，但 Harness 未提供执行沙箱")
        backend = str(getattr(sandbox, "backend", "static"))
        if (
            binding.backend not in {"", "auto"}
            and binding.backend != backend
        ):
            raise RuntimeError(
                "Runtime Sandbox binding 与当前执行环境不一致: "
                f"{binding.backend} != {backend}")
        limits = getattr(sandbox, "resource_limits", None)
        for name in (
            "cpu_seconds", "memory_mb", "storage_mb", "process_limit"):
            expected = getattr(binding, name)
            actual = getattr(limits, name, None)
            if expected is not None and expected != actual:
                raise RuntimeError(
                    f"Runtime Sandbox {name} 与执行环境不一致: "
                    f"{expected} != {actual}")
        if binding.environment is not None:
            contract = binding.environment_contract(
                self._loop.services.core.tool_context.workspace_root)
            capabilities = (
                environment.capabilities
                if environment is not None else
                getattr(sandbox, "environment_capabilities", None)
                if sandbox is not None else
                EnvironmentCapabilities(
                    backend="none",
                    kind=EnvironmentKind.LOCAL_WORKSPACE,
                )
            )
            if capabilities is None:
                capabilities = EnvironmentCapabilities(
                    backend=str(getattr(sandbox, "backend", "static")),
                    kind=EnvironmentKind.LOCAL_WORKSPACE,
                )
            compatibility = evaluate_environment_contract(
                contract, capabilities)
            if not compatibility.allowed:
                raise RuntimeError(
                    "Runtime Environment Contract 不兼容: "
                    + "; ".join(compatibility.errors))

    async def run_turn(
        self,
        user_input: str,
        images: Optional[list[ImageRef]] = None,
        *,
        turn_id: Optional[str] = None,
        tool_allowlist: Optional[list[str]] = None,
        reminder_ids: Optional[Sequence[str]] = None,
        application_request: Optional[ApplicationRequest] = None,
        agent_contract: Optional[AgentContract] = None,
    ) -> str:
        return await self._loop.run_turn(
            user_input,
            images=images,
            turn_id=turn_id,
            tool_allowlist=tool_allowlist,
            reminder_ids=reminder_ids,
            application_request=application_request,
            agent_contract=agent_contract,
        )

    def submit_steering(self, item: SteeringInput | str) -> None:
        self._loop.steering_queue.put_nowait(item)

    def drain_steering(self) -> list[SteeringInput | str]:
        pending: list[SteeringInput | str] = []
        while not self._loop.steering_queue.empty():
            try:
                pending.append(self._loop.steering_queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return pending

    def abort_current_turn(self, reason: str = "用户中止") -> None:
        self._loop.abort_current_turn(reason)

    def interrupt_current_action(
        self,
        reason: str = "用户中断当前 Action",
    ) -> None:
        self._loop.interrupt_current_action(reason)

    async def close_runtime_resources(self) -> None:
        compact_scheduler = self._loop.compact_scheduler
        self._loop.compact_scheduler = None
        if compact_scheduler is not None:
            await compact_scheduler.close()
        memory_dream_scheduler = self._loop.memory_dream_scheduler
        self._loop.memory_dream_scheduler = None
        if memory_dream_scheduler is not None:
            await memory_dream_scheduler.close()
        lsp = self._loop.services.extensions.lsp
        if lsp is not None:
            self._loop.services.extensions.lsp = None
            await lsp.close()
        external_events = (
            self._loop.services.core.tool_context.services.external_events)
        if external_events is not None:
            external_events.close()


class InlineRuntimeResourceRegistry(RuntimeResourceRegistryPort):
    """Compatibility registry for directly constructed AgentRuntime values."""

    def __init__(self) -> None:
        self._resources: list[RuntimeResourcePort] = []
        self._names: set[str] = set()
        self._closed = False
        self.last_errors: tuple[str, ...] = ()

    def register(self, resource: RuntimeResourcePort) -> None:
        if self._closed:
            raise RuntimeError("RuntimeResourceRegistry 已关闭")
        if resource.resource_name in self._names:
            return
        self._names.add(resource.resource_name)
        self._resources.append(resource)

    async def close_all(self) -> tuple[str, ...]:
        if self._closed:
            return self.last_errors
        self._closed = True
        self.last_errors = await close_resources(self._resources)
        return self.last_errors


class AsyncCloseResource(RuntimeResourcePort):
    """Adapt a concrete async close method to RuntimeResourcePort."""

    def __init__(
        self,
        name: str,
        closer: Callable[[], Awaitable[None]],
    ) -> None:
        self._name = name
        self._closer = closer
        self._closed = False

    @property
    def resource_name(self) -> str:
        return self._name

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._closer()


class _RuntimePrincipal:
    """PrincipalPort view backed by a task-scoped RuntimeIdentity."""

    def __init__(self, identity: RuntimeIdentity) -> None:
        self.subject = identity.principal_id
        self.issuer = "" or ""
        self.display_name = identity.principal_id
        self.email_hash = ""
        self.expires_at = 0.0
        self.auth_method = identity.auth_method


def as_turn_control(
    host: AgentLoop | HarnessTurnControlPort,
) -> HarnessTurnControlPort:
    if isinstance(host, AgentLoop):
        return AgentLoopTurnAdapter(host)
    return host


__all__ = [
    "AgentLoopTurnAdapter",
    "AsyncCloseResource",
    "InlineRuntimeResourceRegistry",
    "as_turn_control",
]
