"""交互会话控制层。

负责会话级业务动作：斜杠命令、历史恢复、任务生命周期和 steering。
本模块不得导入终端渲染、PromptWriter 或任何 ``ui.*`` 模块；纯展示命令
（/thinking、/tool-output）由 UI 层处理。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, cast, Mapping, Optional, Sequence

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.context.context_checkpoint_ports import CheckpointLoopPort
from krelcode.decision.agent.turn.assemble.planning import PlanControlPolicy
from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.decision.agent.turn.entry.query import QuerySession
from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.plan_control import PlanControl
from krelcode.contracts.runtime_task import PermissionMode
from krelcode.execution.safety.runtime import PlanApprovalCoordinator, RuntimePermissionManager
from krelcode.contracts.tool import CommandDescriptor, ToolResult, ToolServices
from krelcode.core.events import AgentEvent, EventBus, RunCancelled, RunFailed, RunFinished, RunStarted, StepStarted, ToolCallCompleted, ToolCallStarted
from krelcode.core.layout import WorkspaceLayout
from krelcode.core.messages import ImageRef, SteeringInput
from .continuation import SessionContinuationAdapter
from .recovery_resources import RuntimeResourceInventory
from .lifecycle import SessionLifecycle, WorkspaceSnapshotStore
from .rewind import RewindCoordinator
from .runtime_ports import CheckpointPort
from .commands import (
    CommandContext,
    CommandKind,
    CommandRegistry,
    CommandRequest,
    CommandResult,
    CommandSource,
    CommandSpec,
    CommandTemplate,
    builtin_command_registry,
    normalize_token,
    render_help,
    sync_custom_commands,
    sync_mcp_prompt_commands,
    sync_plugin_commands,
    sync_skill_commands,
)
from .commands.handlers import BUILTIN_HANDLERS, execute_prompt_command
from .commands.ports import (
    CheckpointManagerPort,
    MCPReloadPort,
    MCPSupervisorPort,
    ModelSwitchPort,
    PluginManagerPort,
    PluginReloadPort,
    RewindPort,
    ShellJobCommandPort,
    SkillManagerPort,
    SkillReloadPort,
    SubagentManagerCommandPort,
    UsageTrackerPort,
)

HELP_TEXT = render_help(builtin_command_registry())


class SessionController:
    """拥有会话命令与会话任务状态，不依赖任何 UI 实现。"""

    def __init__(
        self,
        runtime: AgentRuntime | AgentLoop,
        *,
        loop: Optional[AgentLoop] = None,
        session_path: Optional[str] = None,
        sessions_dir: Optional[Path] = None,
        mcp_supervisor: Optional[MCPSupervisorPort] = None,
        mcp_reload: Optional[MCPReloadPort] = None,
        subagents: Optional[SubagentManagerCommandPort] = None,
        checkpoints: Optional[CheckpointPort] = None,
        usage: Optional[UsageTrackerPort] = None,
        model_switch: Optional[ModelSwitchPort] = None,
        skills: Optional[SkillManagerPort] = None,
        skills_reload: Optional[SkillReloadPort] = None,
        plugins: Optional[PluginManagerPort] = None,
        plugins_reload: Optional[PluginReloadPort] = None,
        workspace_root: Optional[Path] = None,
        command_registry: Optional[CommandRegistry] = None,
        permission_manager: Optional[RuntimePermissionManager] = None,
        plan_manager: Optional[PlanApprovalCoordinator] = None,
        rewind: Optional[RewindPort] = None,
        jobs: Optional[ShellJobCommandPort] = None,
    ) -> None:
        if isinstance(runtime, AgentRuntime):
            if loop is None:
                raise ValueError("传入 AgentRuntime 时必须显式提供 Harness loop")
            self.runtime = runtime
            self.loop = loop
        else:
            if loop is not None and loop is not runtime:
                raise ValueError("AgentLoop 与显式 loop 参数不一致")
            self.runtime = AgentRuntime(runtime)
            self.loop = runtime
        self.session_path = session_path
        self.sessions_dir = sessions_dir
        existing_continuation = self.runtime.query_engine.continuation
        self.continuation = (
            existing_continuation
            if isinstance(existing_continuation, SessionContinuationAdapter)
            else SessionContinuationAdapter(
                cast(CheckpointLoopPort, self.loop),
                context_checkpoints=self.loop.services.context.checkpoint,
                memory_store=self.loop.services.session.memory,
                task_runtime=self.runtime.task_runtime,
            )
        )
        self.runtime.set_continuation(self.continuation)
        self.session_lifecycle = SessionLifecycle(
            self.loop,
            sessions_dir,
            session_path,
            runtime=self.runtime,
            redactor=self.loop.services.core.redactor,
            continuation=self.continuation,
        )
        self.mcp_supervisor = (mcp_supervisor
                               if mcp_supervisor is not None
                               else self.runtime.mcp_supervisor)
        self.mcp_reload = (mcp_reload
                           if mcp_reload is not None
                           else self.runtime.mcp_reload)
        self.subagents = (subagents
                          if subagents is not None
                          else self.runtime.subagents)
        self.checkpoints = checkpoints
        self.usage = usage
        self.model_switch = model_switch
        self.jobs = jobs if jobs is not None else self.runtime.shell_jobs
        self.continuation.active_resource_provider = RuntimeResourceInventory(
            shell_jobs=self.jobs,
            subagents=self.subagents,
            mcp=self.mcp_supervisor,
            browser=self.loop.browser_runtime,
        ).active_ids
        self.skills = skills
        self.skills_reload = skills_reload
        self.plugins = (
            plugins if plugins is not None
            else cast(
                Optional[PluginManagerPort],
                self.loop.services.extensions.plugins,
            )
        )
        self.plugins_reload = (
            plugins_reload
            if plugins_reload is not None
            else self.loop.plugin_reload
        )
        self.workspace_root = workspace_root or self.runtime.workspace_root
        self.permission_manager = (
            permission_manager or RuntimePermissionManager(self.loop))
        self.plan_manager = (
            plan_manager or PlanApprovalCoordinator(self.permission_manager))
        self.plan_control_policy = PlanControlPolicy()
        self.rewind = (
            rewind
            or RewindCoordinator(
                runtime=self.runtime,
                loop=self.loop,
                session_lifecycle=self.session_lifecycle,
                plan_manager=self.plan_manager,
                checkpoints=self.checkpoints,
                context_checkpoints=self.loop.services.context.checkpoint,
                context_coordinator=(
                    self.loop.services.context.checkpoint_coordinator),
                continuation=self.continuation,
            )
        )
        self.command_registry = command_registry or builtin_command_registry()
        sync_custom_commands(
            self.command_registry,
            self.loop.services.extensions.custom_commands,
        )
        sync_skill_commands(self.command_registry, self.skills)
        sync_plugin_commands(self.command_registry, self.plugins)
        sync_mcp_prompt_commands(self.command_registry, self.mcp_supervisor)
        self.refresh_tool_services()

    @property
    def active_task(self) -> Optional[asyncio.Task[str]]:
        return self.runtime.active_task

    @property
    def is_running(self) -> bool:
        return self.runtime.is_running

    def start_query(
        self,
        message: str,
        *,
        images: Optional[list[ImageRef]] = None,
        tool_allowlist: Optional[list[str]] = None,
        reminder_ids: Optional[list[str]] = None,
        application_request: Optional[ApplicationRequest] = None,
    ) -> QuerySession:
        """启动一轮查询并返回可消费事件的 QuerySession。"""
        if self.permission_manager.mode.value == "plan":
            message = self.plan_manager.wrap_request(message)
        if not message.startswith("<approved_plan>"):
            mode = self.plan_control_policy.select_mode(
                application_request,
                permission_mode=self.permission_manager.mode,
            )
            self.plan_manager.begin_request(mode)
        return self.runtime.start_query(
            message,
            images=images,
            tool_allowlist=tool_allowlist,
            reminder_ids=reminder_ids,
            application_request=application_request,
        )

    async def start_query_async(
        self,
        message: str,
        *,
        images: Optional[list[ImageRef]] = None,
        tool_allowlist: Optional[list[str]] = None,
        reminder_ids: Optional[list[str]] = None,
        application_request: Optional[ApplicationRequest] = None,
    ) -> QuerySession:
        """Start one query after provisioning its configured Environment."""
        if self.permission_manager.mode.value == "plan":
            message = self.plan_manager.wrap_request(message)
        if not message.startswith("<approved_plan>"):
            mode = self.plan_control_policy.select_mode(
                application_request,
                permission_mode=self.permission_manager.mode,
            )
            self.plan_manager.begin_request(mode)
        starter = getattr(self.runtime, "start_query_with_environment", None)
        if callable(starter):
            return cast(QuerySession, await starter(
                message,
                images=images,
                tool_allowlist=tool_allowlist,
                reminder_ids=reminder_ids,
                application_request=application_request,
            ))
        return self.runtime.start_query(
            message,
            images=images,
            tool_allowlist=tool_allowlist,
            reminder_ids=reminder_ids,
            application_request=application_request,
        )

    def start_run(
        self,
        message: str,
        *,
        images: Optional[list[ImageRef]] = None,
    ) -> asyncio.Task[str]:
        """兼容入口：启动一轮 Agent 执行并返回 task。"""
        return self.runtime.start_turn(message, images=images)

    def steer(
        self,
        message: str,
        *,
        images: Optional[list[ImageRef]] = None,
    ) -> str:
        """把运行中插话放入 runtime steering 队列，返回可见摘要。"""
        return self.runtime.steer(message, images=images)

    def drain_steering(self) -> list[SteeringInput | str]:
        """任务结束后取出未送达插话，避免污染下一轮。"""
        return self.runtime.drain_steering()

    async def execute_shell_shortcut(self, command: str) -> ToolResult:
        """Run a REPL ``!`` command through the guarded direct-tool path."""
        if self.is_running:
            raise RuntimeError("当前任务运行中，不能并发执行 Shell 快捷命令")
        text = str(command).strip()
        if not text:
            raise ValueError("Shell 快捷命令不能为空")
        return await self.loop.execute_direct_tool(
            "run_command", {"command": text})

    async def stop(self) -> bool:
        """取消当前任务；没有活动任务时返回 False。"""
        return await self.runtime.stop()

    async def execute_command(self, user_input: str) -> CommandResult:
        """解析并分发内置业务命令；UI/Control 命令由前台处理。"""
        if not user_input.startswith("/"):
            return CommandResult.unhandled()
        token, _, arguments = user_input.partition(" ")
        spec = self.command_registry.resolve(token)
        if spec is not None and spec.kind not in (
                CommandKind.COMMAND, CommandKind.PROMPT):
            return CommandResult.unhandled()
        name = spec.name if spec is not None else normalize_token(token)
        request = CommandRequest(
            name=name,
            arguments=arguments.strip(),
            raw_text=user_input,
        )
        context = self._command_context(request)
        if spec is not None and spec.kind is CommandKind.PROMPT:
            result = await execute_prompt_command(context)
        else:
            handler = BUILTIN_HANDLERS.get(name)
            if handler is None:
                return CommandResult(
                    handled=True,
                    output=(f"  （未知命令: /{name}，/help 查看可用命令）",),
                )
            result = await handler(context)
        if self.session_lifecycle.session_path is not None:
            self.session_path = str(self.session_lifecycle.session_path)
        self.refresh_tool_services()
        return self._enrich_command_result(result, spec)

    @staticmethod
    def _enrich_command_result(
        result: CommandResult,
        spec: Optional[CommandSpec],
    ) -> CommandResult:
        """Attach a uniform content-light contract to every prompt result."""
        if result.run_prompt is None:
            return result
        template = (
            CommandTemplate.from_spec(spec)
            if spec is not None
            else CommandTemplate.for_source(CommandSource.BUILTIN)
        )
        reminder_ids = tuple(dict.fromkeys((
            *result.reminder_ids,
            *template.reminder_ids,
        )))
        return replace(
            result,
            tool_allowlist=(
                result.tool_allowlist
                if result.tool_allowlist is not None
                else (template.allowed_tools or None)
            ),
            command_source=result.command_source or template.source,
            command_trust=result.command_trust or template.trust,
            reminder_ids=reminder_ids,
            template_hash=result.template_hash or template.template_hash,
        )

    def set_permission_mode(
        self,
        mode: PermissionMode | str,
    ) -> tuple[str, str]:
        """切换模式并让 Plan 协调器同步处理待确认状态。"""
        previous = self.permission_manager.mode
        self.permission_manager.set_mode(mode)
        current = self.permission_manager.mode
        self.plan_manager.on_mode_change(previous, current)
        return previous.value, current.value

    def cycle_permission_mode(self, *, reverse: bool = False) -> tuple[str, str]:
        previous = self.permission_manager.mode
        current = self.permission_manager.cycle_mode(reverse=reverse)
        self.plan_manager.on_mode_change(previous, current)
        return previous.value, current.value

    def record_plan(
        self,
        items: Sequence[str],
        statuses: Sequence[str],
        active_index: int = -1,
        explanation: str = "",
    ) -> None:
        self.plan_manager.record(
            items, statuses, active_index=active_index,
            explanation=explanation,
        )

    def record_plan_control(self, control: PlanControl) -> None:
        """Store a structured plan event for later tools and turns."""
        self.plan_manager.record_control(control)

    def schedule_plan_workflow(self) -> bool:
        """已批准计划若可工作流化，直接由 runtime 推进节点（跳过模型回合）。"""
        trigger = getattr(self.runtime, "schedule_plan_workflow", None)
        if not callable(trigger):
            return False
        try:
            return bool(trigger())
        except Exception:
            return False

    def refresh_tool_services(self) -> None:
        """把命令/MCP 目录刷新为 ToolUseContext 中的只读窄快照。"""
        commands = tuple(
            CommandDescriptor(
                name=spec.invocation,
                description=spec.description,
                kind=spec.kind.value,
                source=spec.source.value,
            )
            for spec in self.command_registry.specs
        )
        mcp_servers: tuple[str, ...] = ()
        if self.mcp_supervisor is not None:
            mcp_servers = tuple(
                str(item["name"]) for item in self.mcp_supervisor.status())
        current_services = self.loop.tool_context.services
        self.loop.tool_context.services = ToolServices(
            commands=commands,
            mcp_servers=mcp_servers,
            external_events=current_services.external_events,
            credentials=current_services.credentials,
            outbound_data_guard=current_services.outbound_data_guard,
            file_scanner=current_services.file_scanner,
            agent_identity_registry=current_services.agent_identity_registry,
            file_versions=current_services.file_versions,
        )

    def _command_context(self, request: CommandRequest) -> CommandContext:
        return CommandContext(
            request=request,
            loop=self.loop,
            command_registry=self.command_registry,
            workspace_root=self.workspace_root,
            tool_context=self.loop.tool_context,
            session_path=self.session_path,
            sessions_dir=self.sessions_dir,
            mcp_supervisor=cast(
                Optional[MCPSupervisorPort], self.mcp_supervisor),
            mcp_reload=self.mcp_reload,
            subagents=cast(
                Optional[SubagentManagerCommandPort], self.subagents),
            checkpoints=self.checkpoints,
            usage=self.usage,
            model_switch=self.model_switch,
            skills=self.skills,
            skills_reload=self.skills_reload,
            plugins=self.plugins,
            plugins_reload=self.plugins_reload,
            session_lifecycle=self.session_lifecycle,
            permission_manager=self.permission_manager,
            plan_manager=self.plan_manager,
            rewind=self.rewind,
            jobs=cast(Optional[ShellJobCommandPort], self.jobs),
            runtime_snapshot=getattr(
                self.loop.services.core, "runtime_snapshot_port", None),
        )


class WorkspaceCheckpointRecorder:
    """Capture pre/post tool workspace snapshots for step-level time travel."""

    def __init__(self, workspace_root: Path, session_id_getter: Optional[Callable[[], str]] = None) -> None:
        self.store = WorkspaceSnapshotStore(workspace_root)
        self._session_id_getter = session_id_getter
        self._session_id = ""
        self._turn_id = ""
        self._step = 0
        self._unsubscribe: Optional[Callable[[], None]] = None
        self.last_error = ""

    def attach(self, bus: EventBus) -> None:
        if self._unsubscribe is None:
            self._unsubscribe = bus.subscribe(self.on_event)

    def detach(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None

    def _sid(self, event: AgentEvent) -> str:
        raw = event
        sid = str(getattr(raw, "session_id", "") or "")
        if not sid and self._session_id_getter is not None:
            try:
                sid = str(self._session_id_getter() or "")
            except Exception:
                sid = ""
        if sid:
            self._session_id = sid
        return self._session_id

    def _capture(self, event: AgentEvent, event_name: str, phase: str,
                 tool_name: str = "", tool_call_id: str = "") -> None:
        try:
            self.store.snapshot(
                session_id=self._sid(event), turn_id=self._turn_id,
                step=self._step, event=event_name, phase=phase,
                tool_name=tool_name, tool_call_id=tool_call_id,
                created_at=float(getattr(event, "observed_at", 0.0) or time.time()),
                force=phase in {"pre_tool", "post_tool", "final"})
            self.last_error = ""
        except (OSError, ValueError, TypeError) as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"

    def on_event(self, event: AgentEvent) -> None:
        if isinstance(event, RunStarted):
            self._turn_id = event.turn_id
            self._step = 0
            self._capture(event, "run_started", "baseline")
        elif isinstance(event, StepStarted):
            self._step = max(0, int(event.step))
            self._capture(event, "step_started", "baseline")
        elif isinstance(event, ToolCallStarted):
            self._capture(event, "tool_call_started", "pre_tool",
                          event.tool_call.name, event.tool_call.id)
        elif isinstance(event, ToolCallCompleted):
            self._capture(event, "tool_call_completed", "post_tool",
                          event.tool_call.name, event.tool_call.id)
        elif isinstance(event, (RunFinished, RunCancelled, RunFailed)):
            self._capture(event, "run_finished", "final")
            self._turn_id = ""
            self._step = 0
