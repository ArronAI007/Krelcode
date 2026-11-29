"""Agent 执行推进层的统一门面。

外层（会话控制、headless、未来 API）通过 AgentRuntime 启动/停止任务、
提交 steering、运行单次 prompt，并在结束时统一释放后台资源。它不负责
终端渲染、斜杠命令或依赖装配；那些边界分别属于 UI、session 和 app。
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import replace
from pathlib import Path
from typing import (
    Awaitable,
    Callable,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    cast,
)

from krelcode.core.events import (
    AgentEvent,
    CompactCheckpointCreated,
    ContextCheckpointCreated,
    EventBus,
    LoopPhaseChanged,
    ToolCallCompleted,
    ToolCallStarted,
)
from krelcode.contracts.loop import WaitCondition, WaitKind
from krelcode.core.messages import ImageRef, SteeringInput
from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.agent import AgentContract
from krelcode.contracts.acceptance import AcceptanceEvaluatorPort
from krelcode.contracts.environment import EnvironmentInstance, EnvironmentRuntimePort
from krelcode.contracts.governance import ControlPlanePort
from krelcode.contracts.runtime import (
    HarnessTurnControlPort,
    RuntimeCheckpointRef,
    HarnessReleaseIdentity,
    RuntimeIdentity,
    RuntimeSnapshot,
    RuntimeResourceRegistryPort,
    RuntimeStateRef,
    RuntimeTaskRuntimePort,
    RuntimeContinuationPort,
    RuntimeRetryPolicy,
    RuntimeSandboxBinding,
    RuntimeTaskState,
)
from krelcode.contracts.task_lifecycle import (
    SideEffectIdentity,
    SideEffectStatus,
    TaskAttachment,
    TaskCancelMode,
    TaskContinuation,
    TaskEventCursor,
    TaskSideEffectRecord,
)
from krelcode.contracts.tool import SideEffectKind, ToolDescriptor
from krelcode.contracts.verification import VerificationLevel, VerifierPort
from krelcode.agent.turn.loop import AgentLoop
from krelcode.agent.turn.query import QueryEngine, QuerySession
from krelcode.agent.turn.runtime_adapter import (
    AsyncCloseResource,
    InlineRuntimeResourceRegistry,
    as_turn_control,
)
from krelcode.agent.turn.steering_control import (
    interrupt_action,
    record_directive_event,
    submit_task_directive,
)
from krelcode.agent.turn.environment_runtime import EnvironmentRuntimeMixin


class _SubagentRuntimePort(Protocol):
    async def shutdown(self) -> None: ...


class _MCPSupervisorPort(Protocol):
    def status(self) -> Sequence[Mapping[str, object]]: ...
    async def close_all(self) -> None: ...


class _ShellJobsRuntimePort(Protocol):
    async def shutdown(self) -> None: ...


class HarnessRuntimeFacade(EnvironmentRuntimeMixin):
    """Runtime-facing facade for one semantic Agent session.

    Physical task scheduling and leases live in ``RuntimeTaskRuntimePort``
    implementations such as ``LocalTaskRuntime``.  This facade only translates
    Harness controls and Query events to the runtime boundary.
    """

    def __init__(
        self,
        loop: AgentLoop | HarnessTurnControlPort,
        *,
        subagents: Optional[_SubagentRuntimePort] = None,
        mcp_supervisor: Optional[_MCPSupervisorPort] = None,
        mcp_reload: Optional[Callable[[], Awaitable[Sequence[str]]]] = None,
        shell_jobs: Optional[_ShellJobsRuntimePort] = None,
        acceptance_evaluator: Optional[AcceptanceEvaluatorPort] = None,
        verification_ports: Optional[
            Mapping[VerificationLevel | str, VerifierPort]
        ] = None,
        control_plane: Optional[ControlPlanePort] = None,
        task_runtime: Optional[RuntimeTaskRuntimePort] = None,
        resource_registry: Optional[RuntimeResourceRegistryPort] = None,
        strict_application_request: bool = False,
        runtime_identity: Optional[RuntimeIdentity] = None,
        harness_release: Optional[HarnessReleaseIdentity] = None,
        retry_policy: Optional[RuntimeRetryPolicy] = None,
        sandbox_binding: Optional[RuntimeSandboxBinding] = None,
        continuation: Optional[RuntimeContinuationPort] = None,
        environment_runtime: Optional[EnvironmentRuntimePort] = None,
    ) -> None:
        self._turn = as_turn_control(loop)
        self.subagents = subagents
        self.mcp_supervisor = mcp_supervisor
        self.mcp_reload = mcp_reload
        self.shell_jobs = (
            shell_jobs
            if shell_jobs is not None
            else cast(Optional[_ShellJobsRuntimePort], self._turn.shell_jobs)
        )
        self._task: Optional[asyncio.Task[str]] = None
        self._query: Optional[QuerySession] = None
        self._session_id = ""
        self._closed = False
        self.last_close_errors: tuple[str, ...] = ()
        self.task_runtime = task_runtime
        self._directive_sequence = 0
        self.resource_registry = (
            resource_registry or InlineRuntimeResourceRegistry())
        self.query_engine = QueryEngine(
            self._turn,
            task_runtime=task_runtime,
            require_application_request=strict_application_request,
            runtime_identity=runtime_identity,
            harness_release=harness_release,
            retry_policy=retry_policy,
            sandbox_binding=sandbox_binding,
            continuation=continuation,
        )
        self.environment_runtime = environment_runtime
        self._turn.set_acceptance_evaluator(acceptance_evaluator)
        self._turn.set_verification_ports(verification_ports)
        self._turn.set_control_plane(control_plane)
        self._turn.set_runtime_snapshot_provider(self._runtime_snapshot)
        self.resource_registry.register(AsyncCloseResource(
            "harness",
            self._turn.close_runtime_resources,
        ))
        if self.subagents is not None:
            self.resource_registry.register(AsyncCloseResource(
                "subagents",
                self.subagents.shutdown,
            ))
        if self.shell_jobs is not None:
            self.resource_registry.register(AsyncCloseResource(
                "shell_jobs",
                self.shell_jobs.shutdown,
            ))
        if self.mcp_supervisor is not None:
            self.resource_registry.register(AsyncCloseResource(
                "mcp",
                self.mcp_supervisor.close_all,
            ))
        self._unsubscribe_checkpoints = self.bus.subscribe(
            self._record_checkpoint_event)
        self._unsubscribe_side_effects = self.bus.subscribe(
            self._record_side_effect_event)
        self._unsubscribe_directives = self.bus.subscribe(
            self._record_directive_event)

    @property
    def loop(self) -> AgentLoop:
        """Legacy AgentLoop view retained for session command adapters."""
        loop = getattr(self._turn, "loop", None)
        if not isinstance(loop, AgentLoop):
            raise RuntimeError("当前 Harness 端口不暴露 AgentLoop 兼容视图")
        return loop

    @property
    def turn_host(self) -> HarnessTurnControlPort:
        return self._turn

    def _runtime_snapshot(self, base: RuntimeSnapshot) -> RuntimeSnapshot:
        """每轮开始时刷新 MCP 健康状态，其余配置保持不可变快照。"""
        alive: frozenset[str] = frozenset()
        health_known = self.mcp_supervisor is not None
        if self.mcp_supervisor is not None:
            alive = frozenset(
                str(item["name"]) for item in self.mcp_supervisor.status()
                if item.get("alive"))
        return replace(
            base,
            alive_mcp_servers=alive,
            mcp_health_known=health_known,
        )

    @property
    def bus(self) -> EventBus:
        return self._turn.bus

    @property
    def workspace_root(self) -> Path:
        return self._turn.workspace_root

    @property
    def tool_names(self) -> list[str]:
        return list(self._turn.tool_names)

    @property
    def current_action_id(self) -> str:
        return self._turn.current_action_id

    @property
    def active_task(self) -> Optional[asyncio.Task[str]]:
        return self._task

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def run_once(
        self,
        message: str,
        *,
        images: Optional[list[ImageRef]] = None,
        tool_allowlist: Optional[list[str]] = None,
        reminder_ids: Optional[list[str]] = None,
        application_request: Optional[ApplicationRequest] = None,
        agent_contract: Optional[AgentContract] = None,
        task_id: str = "",
        parent_task_id: str = "",
        idempotency_key: str = "",
        call_id: str = "",
        continuation: Optional[TaskContinuation] = None,
        cancel_mode: TaskCancelMode | str = TaskCancelMode.COOPERATIVE,
        environment: Optional[EnvironmentInstance] = None,
    ) -> str:
        """执行一次完整 turn；供 headless/API 复用。"""
        query = self.start_query(
            message,
            images=images,
            tool_allowlist=tool_allowlist,
            reminder_ids=reminder_ids,
            application_request=application_request,
            agent_contract=agent_contract,
            task_id=task_id,
            parent_task_id=parent_task_id,
            idempotency_key=idempotency_key,
            call_id=call_id,
            continuation=continuation,
            cancel_mode=cancel_mode,
            environment=environment,
        )
        async for _ in query.events:
            pass
        return await query.wait()

    def bind_session(self, session_id: Optional[str]) -> None:
        """绑定持久会话 id；每轮由 AgentLoop 生成新的 turn snapshot。"""
        self._session_id = session_id or ""
        self._turn.bind_session(session_id)

    def set_continuation(
        self,
        continuation: Optional[RuntimeContinuationPort],
    ) -> None:
        self.query_engine.continuation = continuation

    def _record_checkpoint_event(self, event: AgentEvent) -> None:
        """Project Harness checkpoint events into physical task state."""
        if self.task_runtime is None or self._query is None:
            return
        if isinstance(event, LoopPhaseChanged):
            if event.phase == "waiting":
                raw_wait = event.transition.get("waiting")
                wait = raw_wait if isinstance(raw_wait, Mapping) else {}
                self.task_runtime.record_waiting(
                    self._query.task_id,
                    WaitCondition(
                        kind=str(wait.get("kind") or WaitKind.EXTERNAL_EVENT.value),
                        request_id=str(wait.get("request_id") or ""),
                        reason=str(wait.get("reason") or event.reason),
                        resume_token=str(wait.get("resume_token") or ""),
                    ),
                )
                capture = getattr(
                    self.query_engine.continuation, "capture_current", None)
                if callable(capture):
                    try:
                        self.task_runtime.record_continuation(
                            self._query.task_id,
                            capture(task_id=self._query.task_id),
                        )
                    except (KeyError, RuntimeError):
                        pass
            elif event.previous_phase == "waiting":
                self.task_runtime.record_resumed(self._query.task_id)
            return
        if isinstance(event, ContextCheckpointCreated):
            task_state = self.task_runtime.inspect(self._query.task_id)
            pending = _pending_side_effect_ids(task_state)
            checkpoint = RuntimeCheckpointRef(
                checkpoint_id=event.checkpoint_id,
                kind="context",
                session_id=event.session_id or self._session_id,
                turn_id=event.turn_id or self._query.turn_id,
                task_id=self._query.task_id,
                digest=event.history_hash,
                safe_to_resume=not pending,
                state_snapshot_id=self.task_runtime.state_ref(
                    self._query.task_id).state_id,
                environment_digest=task_state.environment_digest,
                pending_side_effects=pending,
                created_at=time.time(),
            )
        elif isinstance(event, CompactCheckpointCreated):
            task_state = self.task_runtime.inspect(self._query.task_id)
            pending = _pending_side_effect_ids(task_state)
            checkpoint = RuntimeCheckpointRef(
                checkpoint_id=event.checkpoint_id,
                kind="compact",
                session_id=self._session_id,
                turn_id=self._query.turn_id,
                task_id=self._query.task_id,
                digest=event.summary_digest,
                safe_to_resume=not pending,
                state_snapshot_id=self.task_runtime.state_ref(
                    self._query.task_id).state_id,
                environment_digest=task_state.environment_digest,
                pending_side_effects=pending,
                created_at=time.time(),
            )
        else:
            return
        self.task_runtime.record_checkpoint(
            self._query.task_id, checkpoint)
        capture = getattr(self.query_engine.continuation, "capture_current", None)
        if callable(capture):
            try:
                self.task_runtime.record_continuation(
                    self._query.task_id,
                    capture(
                        task_id=self._query.task_id,
                        checkpoint_id=checkpoint.checkpoint_id,
                    ),
                )
            except (KeyError, RuntimeError):
                pass

    def _record_side_effect_event(self, event: AgentEvent) -> None:
        if self.task_runtime is None or self._query is None:
            return
        if isinstance(event, ToolCallStarted):
            self._begin_side_effect_attempt(event.tool_call)
            return
        if isinstance(event, ToolCallCompleted):
            self._complete_side_effect_attempt(event)
            return

    def _side_effect_descriptor(
        self,
        tool_call: object,
    ) -> ToolDescriptor | None:
        name = str(getattr(tool_call, "name", "") or "")
        descriptor = self.loop.services.core.registry.descriptor(name)
        if descriptor is None:
            return None
        if SideEffectKind(descriptor.side_effect.kind) is SideEffectKind.NONE:
            return None
        return descriptor

    def _side_effect_identity(
        self,
        tool_call: object,
    ) -> SideEffectIdentity:
        arguments = getattr(tool_call, "arguments", {})
        return SideEffectIdentity.derive(
            task_id=self._query.task_id if self._query is not None else "",
            turn_id=self._query.turn_id if self._query is not None else "",
            tool_name=str(getattr(tool_call, "name", "") or ""),
            tool_call_id=str(getattr(tool_call, "id", "") or ""),
            arguments=arguments if isinstance(arguments, Mapping) else {},
        )

    def _record_effect_resource(self, tool_call: object) -> str:
        arguments = getattr(tool_call, "arguments", {})
        values = arguments if isinstance(arguments, Mapping) else {}
        name = str(getattr(tool_call, "name", "") or "")
        return str(
            values.get("path")
            or values.get("file_path")
            or values.get("command")
            or name
        )

    def _begin_side_effect_attempt(self, tool_call: object) -> None:
        if self.task_runtime is None or self._query is None:
            return
        descriptor = self._side_effect_descriptor(tool_call)
        if descriptor is None:
            return
        contract = descriptor.side_effect
        identity = self._side_effect_identity(tool_call)
        state = self.task_runtime.inspect(self._query.task_id)
        if any(
            item.effect_id == identity.effect_id
            for item in state.side_effects
        ):
            return
        self.task_runtime.record_side_effect(
            self._query.task_id,
            TaskSideEffectRecord(
                effect_id=identity.effect_id,
                task_id=self._query.task_id,
                kind=SideEffectKind(contract.kind).value,
                resource=self._record_effect_resource(tool_call),
                status=SideEffectStatus.PENDING,
                idempotency_key=identity.idempotency_key,
                attempt_id=identity.attempt_id,
                request_digest=identity.request_digest,
                compensation=contract.compensation,
                preflight={
                    "check": contract.preflight_check,
                    "status": "required",
                    "confirmed": False,
                },
                metadata={
                    "tool_call_id": str(getattr(tool_call, "id", "") or ""),
                    "preflight_check": contract.preflight_check,
                    "replay_safe": contract.replay_safe,
                    "idempotent": contract.idempotent,
                },
            ),
        )

    def _complete_side_effect_attempt(self, event: ToolCallCompleted) -> None:
        if self.task_runtime is None or self._query is None:
            return
        tool_call = event.tool_call
        descriptor = self._side_effect_descriptor(tool_call)
        if descriptor is None:
            return
        contract = descriptor.side_effect
        identity = self._side_effect_identity(tool_call)
        error_kind = str(event.diagnostics.get("error_kind") or "")
        not_applied = {
            "tool_unavailable",
            "unknown_tool",
            "tool_not_executable",
            "invalid_arguments_json",
            "schema_validation",
            "governance_denied",
            "hook_blocked",
            "contract_approval_missing",
            "permission_denied",
            "policy_exception",
        }
        if not event.is_error:
            status = SideEffectStatus.COMMITTED
        elif error_kind in not_applied:
            status = SideEffectStatus.NOT_APPLIED
        else:
            status = SideEffectStatus.UNKNOWN
        evidence = {
            "tool_call_id": str(getattr(tool_call, "id", "") or ""),
            "output_digest": hashlib.sha256(
                event.content.encode("utf-8")).hexdigest(),
            "is_error": event.is_error,
            "error_kind": error_kind,
            "idempotent": contract.idempotent,
            "replay_safe": contract.replay_safe,
        }
        state = self.task_runtime.inspect(self._query.task_id)
        if any(item.effect_id == identity.effect_id for item in state.side_effects):
            self.task_runtime.update_side_effect(
                self._query.task_id,
                identity.effect_id,
                status,
                evidence=evidence,
            )
            return
        self.task_runtime.record_side_effect(
            self._query.task_id,
            TaskSideEffectRecord(
                effect_id=identity.effect_id,
                task_id=self._query.task_id,
                kind=SideEffectKind(contract.kind).value,
                resource=self._record_effect_resource(tool_call),
                status=status,
                idempotency_key=identity.idempotency_key,
                attempt_id=identity.attempt_id,
                request_digest=identity.request_digest,
                compensation=contract.compensation,
                preflight={
                    "check": contract.preflight_check,
                    "status": "not_run",
                    "confirmed": False,
                },
                evidence=evidence,
                metadata={
                    "preflight_check": contract.preflight_check,
                    "replay_safe": contract.replay_safe,
                    "idempotent": contract.idempotent,
                },
            ),
        )

    def start_query(
        self,
        message: str,
        *,
        images: Optional[list[ImageRef]] = None,
        tool_allowlist: Optional[list[str]] = None,
        reminder_ids: Optional[list[str]] = None,
        application_request: Optional[ApplicationRequest] = None,
        agent_contract: Optional[AgentContract] = None,
        task_id: str = "",
        parent_task_id: str = "",
        session_id: str = "",
        idempotency_key: str = "",
        call_id: str = "",
        continuation: Optional[TaskContinuation] = None,
        cancel_mode: TaskCancelMode | str = TaskCancelMode.COOPERATIVE,
        environment: Optional[EnvironmentInstance] = None,
    ) -> QuerySession:
        """启动一条可消费 QueryEvent 流；同一 Runtime 不允许并发两轮。"""
        if self.is_running:
            raise RuntimeError("已有任务正在运行")
        self._query = self.query_engine.start(
            message,
            images=images,
            tool_allowlist=tool_allowlist,
            reminder_ids=reminder_ids,
            application_request=application_request,
            agent_contract=agent_contract,
            task_id=task_id,
            parent_task_id=parent_task_id,
            session_id=session_id or self._session_id,
            idempotency_key=idempotency_key,
            call_id=call_id,
            continuation=continuation,
            cancel_mode=cancel_mode,
            environment=environment,
        )
        self._task = self._query.task
        return self._query

    def start_turn(
        self,
        message: str,
        *,
        images: Optional[list[ImageRef]] = None,
        application_request: Optional[ApplicationRequest] = None,
    ) -> asyncio.Task[str]:
        """兼容入口：启动后台 turn 并返回底层 task。"""
        return self.start_query(
            message,
            images=images,
            application_request=application_request,
        ).task

    steer = submit_task_directive

    def drain_steering(self) -> list[SteeringInput | str]:
        """取走任务结束后未送达的 steering 项。"""
        return [
            item.text
            if isinstance(item, SteeringInput) and not item.images
            else item
            for item in self._turn.drain_steering()
        ]

    async def stop(self) -> bool:
        """取消当前 turn 并等待清理；无活动任务返回 False。"""
        task = self._task
        if task is None or task.done():
            self._task = None
            return False
        if self._query is not None:
            self._turn.abort_current_turn()
            await self._query.cancel()
        else:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._query = None
        self._task = None
        return True

    interrupt_current_action = interrupt_action

    def _record_directive_event(self, event: AgentEvent) -> None:
        record_directive_event(self, event)

    async def reload_mcp(self) -> Sequence[str]:
        if self.mcp_reload is None:
            return []
        return await self.mcp_reload()

    async def close(self) -> None:
        """释放子代理与 MCP 后台资源；可重复调用。"""
        if self._closed:
            return
        self._closed = True
        await self.stop()
        self._unsubscribe_checkpoints()
        self._unsubscribe_side_effects()
        self._unsubscribe_directives()
        self.last_close_errors = await self.resource_registry.close_all()

    def inspect_task(self, task_id: Optional[str] = None) -> Optional[RuntimeTaskState]:
        """Return physical state without exposing the underlying asyncio task."""
        if self.task_runtime is None:
            return None
        resolved = task_id or (
            self._query.task_id if self._query is not None else "")
        if not resolved:
            return None
        return self.task_runtime.inspect(resolved)

    def task_state_ref(
        self,
        task_id: Optional[str] = None,
    ) -> Optional[RuntimeStateRef]:
        """Return an opaque immutable reference to the current task state."""
        if self.task_runtime is None:
            return None
        resolved = task_id or (
            self._query.task_id if self._query is not None else "")
        if not resolved:
            return None
        return self.task_runtime.state_ref(resolved)

    def checkpoint_task(
        self,
        task_id: Optional[str] = None,
    ) -> Optional[RuntimeCheckpointRef]:
        """Return the task's latest durable checkpoint reference."""
        if self.task_runtime is None:
            return None
        resolved = task_id or (
            self._query.task_id if self._query is not None else "")
        if not resolved:
            return None
        return self.task_runtime.checkpoint(resolved)

    def detach_task(self, task_id: Optional[str] = None) -> Optional[TaskAttachment]:
        if self.task_runtime is None:
            return None
        resolved = task_id or (
            self._query.task_id if self._query is not None else "")
        if not resolved:
            return None
        if self._query is not None and self._query.task_id == resolved:
            return self._query.detach()
        return self.task_runtime.attach(resolved)

    def task_events(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1_000,
    ) -> Sequence[Mapping[str, object]]:
        if self.task_runtime is None:
            return ()
        return self.task_runtime.read_events(
            task_id,
            after_sequence=after_sequence,
            limit=limit,
        )

    def attach_task(self, task_id: str) -> Optional[TaskAttachment]:
        if self.task_runtime is None:
            return None
        try:
            return self.task_runtime.attach(task_id)
        except KeyError:
            return None

    async def cancel_task(self, task_id: str) -> bool:
        if self.task_runtime is None:
            return False
        return await self.task_runtime.cancel(task_id)

    async def pause_task(self, task_id: str) -> bool:
        if self.task_runtime is None:
            return False
        return await self.task_runtime.pause(task_id)

    async def resume_task(self, task_id: str) -> bool:
        if self.task_runtime is None:
            return False
        return await self.task_runtime.resume(task_id)

    async def recover_task(
        self,
        task_id: str,
        *,
        detach: bool = True,
    ) -> QuerySession:
        if self.task_runtime is None:
            raise RuntimeError("Runtime 未配置 task runtime")
        if self.is_running:
            raise RuntimeError("已有任务正在运行")
        self._query = await self.query_engine.recover(
            task_id, detach=detach, session_id=self._session_id)
        self._task = self._query.task
        return self._query

    def compensate_side_effect(
        self,
        task_id: str,
        effect_id: str,
        *,
        succeeded: bool,
        compensation: str = "",
        evidence: Optional[Mapping[str, object]] = None,
    ) -> bool:
        if self.task_runtime is None:
            return False
        try:
            self.task_runtime.update_side_effect(
                task_id,
                effect_id,
                (
                    SideEffectStatus.COMPENSATED
                    if succeeded else SideEffectStatus.COMPENSATION_FAILED
                ),
                compensation=compensation,
                evidence=evidence,
            )
        except KeyError:
            return False
        return True

    def reconcile_side_effect(
        self,
        effect_id: str,
        status: SideEffectStatus | str,
        *,
        evidence: Optional[Mapping[str, object]] = None,
        preflight: Optional[Mapping[str, object]] = None,
    ) -> bool:
        if self.task_runtime is None or self._query is None:
            return False
        try:
            self.task_runtime.update_side_effect(
                self._query.task_id,
                effect_id,
                status,
                evidence=evidence,
                preflight=preflight,
            )
        except KeyError:
            return False
        return True


def _pending_side_effect_ids(state: RuntimeTaskState) -> tuple[str, ...]:
    return tuple(
        item.effect_id for item in state.side_effects
        if SideEffectStatus(item.status) in {
            SideEffectStatus.PENDING,
            SideEffectStatus.UNKNOWN,
        }
    )


# Public compatibility name retained while callers migrate to the explicit
# Harness/Production Runtime split.
AgentRuntime = HarnessRuntimeFacade


__all__ = ["AgentRuntime", "HarnessRuntimeFacade"]
