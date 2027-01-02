"""交互会话控制层。

负责会话级业务动作：斜杠命令、历史恢复、任务生命周期和 steering。
本模块不得导入终端渲染、PromptWriter 或任何 ``ui.*`` 模块；纯展示命令
（/thinking、/tool-output）由 UI 层处理。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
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
from krelcode.core.fsutils import DerivedResultStore, run_providers_parallel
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


# -- Optional evidence-grounded LLM-as-a-Judge diagnosis enhancement -------------------
class JudgeError(RuntimeError):
    """LLM Judge request/validation error (visible, non-authoritative)."""
    def __init__(self, message: str, *, code: str = "judge_error") -> None:
        super().__init__(message)
        self.code = code
class RubricJudgeProvider:
    """Deterministic offline fallback; never calls a model or network."""
    name = "rubric-v1"
    def judge(self, packet: Mapping[str, object]) -> Mapping[str, object]:
        diagnosis = packet.get("diagnosis")
        report = diagnosis if isinstance(diagnosis, Mapping) else {}
        findings: list[dict[str, object]] = []
        ranked: list[dict[str, object]] = []
        for item in report.get("collaboration_findings", []) if isinstance(report.get("collaboration_findings"), list) else []:
            if not isinstance(item, Mapping):
                continue
            mode = str(item.get("mode") or "")
            if not mode:
                continue
            findings.append({
                "mode": mode,
                "category": str(item.get("family") or "coordination"),
                "sequence": item.get("sequence"),
                "span_id": item.get("span_id"),
                "confidence": item.get("confidence", 0.5),
                "evidence_refs": list(item.get("evidence") or []),
                "rationale": str(item.get("detail") or mode),
            })
        for check in report.get("constraint_checks", []) if isinstance(report.get("constraint_checks"), list) else []:
            if not isinstance(check, Mapping) or check.get("verdict") == "passed":
                continue
            findings.append({
                "mode": str(check.get("constraint_id") or "constraint"),
                "category": "constraint",
                "sequence": check.get("sequence"),
                "span_id": check.get("span_id"),
                "confidence": 0.75,
                "evidence_refs": list(check.get("evidence") or []),
                "rationale": str(check.get("detail") or "constraint issue"),
            })
        for item in report.get("root_cause_candidates", []) if isinstance(report.get("root_cause_candidates"), list) else []:
            if not isinstance(item, Mapping):
                continue
            ranked.append({
                "mode": str(item.get("mode") or "unknown"),
                "sequence": item.get("sequence"),
                "span_id": item.get("span_id"),
                "confidence": item.get("confidence", 0.5),
                "evidence_refs": list(item.get("evidence") or []),
                "reason": str(item.get("detail") or item.get("suggestion") or ""),
            })
        proposed: list[dict[str, object]] = []
        critical = report.get("critical") if isinstance(report, Mapping) else None
        if isinstance(critical, Mapping) and critical.get("mode"):
            proposed.append({"constraint_id": "judge.no-terminal-failure",
                             "kind": "event_absent", "event_name": "run_failed"})
        return {"findings": findings[:20], "ranked_root_causes": ranked[:12],
                "proposed_constraints": proposed}
class DiagnosisJudgeService:
    """Evidence-grounded, cached, budgeted advisory judge over diagnosis data.
    The judge never mutates events, never changes authoritative verdicts and
    rejects findings without valid evidence references.
    """
    PROMPT_VERSION = "judge-v1"
    ALLOWED_MODES = frozenset({
        "reasoning_action_mismatch", "premature_termination", "repeated_tool_loop",
        "handoff_information_loss", "no_progress", "goal_drift",
        "context_forgetting", "behavior_consistency", "cumulative_errors",
        "prompt_context", "output_consistency", "aspect_coverage",
        "policy.security", "permission.approval", "tool.arguments",
        "side_effect.safety", "acceptance.contract", "plan.progress",
        "run.terminal", "root_cause", "constraint",
    })
    def __init__(
        self,
        workspace_root: Path,
        *,
        enabled: bool = True,
        provider: object | None = None,
        max_calls_per_run: int = 5,
        cache_ttl_seconds: int = 3600,
        redactor: object | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).expanduser().resolve()
        self.layout = WorkspaceLayout.for_workspace(self.workspace_root)
        self.enabled = bool(enabled)
        self.provider = provider or RubricJudgeProvider()
        self.provider_name = str(getattr(self.provider, "name", "") or type(self.provider).__name__)
        self.max_calls_per_run = max(1, min(int(max_calls_per_run), 100))
        self.cache_ttl_seconds = max(0, int(cache_ttl_seconds))
        self.redactor = redactor
        self.cache_root = self.layout.observability / "judgements"
        self.budget_root = self.cache_root / "budget"
        self.result_store = DerivedResultStore(
            self.cache_root, budget_root=self.budget_root,
            max_calls_per_run=self.max_calls_per_run,
            cache_ttl_seconds=self.cache_ttl_seconds)
    def _evidence(self, run_id: str, events: Sequence[Mapping[str, object]],
                  diagnosis: Mapping[str, object]) -> tuple[dict[str, object], set[str], dict[int, str]]:
        ordered = sorted((dict(e) for e in events if isinstance(e, Mapping)),
                         key=lambda e: int(str(e.get("sequence") or 0) or 0))
        valid_refs: set[str] = set(); seq_to_span: dict[int, str] = {}
        samples: list[dict[str, object]] = []
        allowed_payload = {"is_error", "error", "error_kind", "error_category", "outcome", "termination",
                           "status", "decision", "reason", "step", "attempt_index", "model", "provider",
                           "tool_name", "passed", "failure_class", "strategy", "retryable"}
        for event in ordered:
            seq = int(str(event.get("sequence") or 0) or 0)
            span = str(event.get("span_id") or "")
            if seq: valid_refs.add(f"seq:{seq}")
            if span: valid_refs.add(f"span:{span}")
            if event.get("event_id"): valid_refs.add(f"event:{event.get('event_id')}")
            seq_to_span[seq] = span
            raw_payload = event.get("payload")
            payload: Mapping[str, Any] = raw_payload if isinstance(raw_payload, Mapping) else {}
            projected = {}
            for key in sorted(allowed_payload):
                if key in payload:
                    value = payload.get(key)
                    if isinstance(value, (str, int, float, bool)) or value is None:
                        projected[key] = str(value)[:200] if isinstance(value, str) else value
            samples.append({"sequence": seq, "name": str(event.get("name") or ""),
                            "span_id": span, "payload": projected})
        report: Mapping[str, Any] = diagnosis if isinstance(diagnosis, Mapping) else {}
        raw_roots = report.get("root_cause_candidates")
        raw_checks = report.get("constraint_checks")
        raw_findings = report.get("collaboration_findings")
        summary = {
            "critical": report.get("critical"),
            "root_cause_candidates": list(raw_roots[:8]) if isinstance(raw_roots, list) else [],
            "constraint_checks": [c for c in (raw_checks if isinstance(raw_checks, list) else []) if isinstance(c, Mapping) and c.get("verdict") != "passed"][:20],
            "collaboration_findings": list(raw_findings[:12]) if isinstance(raw_findings, list) else [],
            "rerun_plan": report.get("rerun_plan", {}),
        }
        return {
            "run_id": run_id,
            "diagnosis": summary,
            "event_samples": samples[-50:],
        }, valid_refs, seq_to_span
    def _validate_findings(
        self,
        raw: object,
        valid_refs: set[str],
        seq_to_span: Mapping[int, str],
    ) -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]]:
        payload = raw if isinstance(raw, Mapping) else {}
        findings: list[dict[str, object]] = []
        rejected: list[dict[str, object]] = []
        raw_findings = payload.get("findings")
        for item in raw_findings if isinstance(raw_findings, list) else []:
            if not isinstance(item, Mapping):
                rejected.append({"reason": "invalid_finding_shape"}); continue
            mode = str(item.get("mode") or "")
            refs = item.get("evidence_refs")
            refs_list = [str(ref) for ref in refs if str(ref) in valid_refs] if isinstance(refs, (list, tuple)) else []
            sequence = item.get("sequence")
            if isinstance(sequence, (int, float)) and int(sequence) not in seq_to_span:
                rejected.append({"mode": mode, "reason": "unknown_sequence", "sequence": sequence}); continue
            if mode not in self.ALLOWED_MODES:
                rejected.append({"mode": mode, "reason": "mode_not_allowed"}); continue
            if not refs_list:
                rejected.append({"mode": mode, "reason": "missing_or_unknown_evidence_ref"}); continue
            try:
                confidence = max(0.0, min(1.0, float(str(item.get("confidence", 0.5)))))
            except ValueError:
                confidence = 0.5
            rationale = str(item.get("rationale") or "")[:500]
            if self.redactor is not None and hasattr(self.redactor, "redact"):
                rationale = str(self.redactor.redact(rationale))
            findings.append({
                "mode": mode, "category": str(item.get("category") or "semantic")[:40],
                "sequence": int(sequence) if isinstance(sequence, (int, float)) else 0,
                "span_id": str(item.get("span_id") or (seq_to_span.get(int(sequence)) if isinstance(sequence, (int, float)) else "") or ""),
                "confidence": round(confidence, 3), "evidence_refs": refs_list,
                "rationale": rationale, "authoritative": False, "derived": True,
            })
        ranked: list[dict[str, object]] = []
        raw_ranked = payload.get("ranked_root_causes")
        for item in raw_ranked if isinstance(raw_ranked, list) else []:
            if not isinstance(item, Mapping):
                continue
            mode = str(item.get("mode") or "unknown")
            refs = item.get("evidence_refs")
            refs_list = [str(ref) for ref in refs if str(ref) in valid_refs] if isinstance(refs, (list, tuple)) else []
            if not refs_list:
                rejected.append({"mode": mode, "reason": "root_cause_missing_evidence"}); continue
            ranked.append({
                "mode": mode, "sequence": item.get("sequence"), "span_id": str(item.get("span_id") or ""),
                "confidence": item.get("confidence", 0.5), "evidence_refs": refs_list,
                "reason": str(item.get("reason") or "")[:300],
            })
        return findings, ranked, rejected
    def judge_run(
        self,
        run_id: str,
        events: Sequence[Mapping[str, object]],
        *,
        diagnosis: Mapping[str, object] | None = None,
        force: bool = False,
    ) -> dict[str, object]:
        if not self.enabled:
            raise JudgeError("judge 未启用", code="judge_disabled")
        packet, valid_refs, seq_to_span = self._evidence(run_id, events, diagnosis or {})
        source_digest = self.result_store.digest(packet)
        cache_key = self.result_store.digest({"source": source_digest, "provider": self.provider_name,
                                              "prompt": self.PROMPT_VERSION})
        now = time.time()
        if not force:
            cached = self.result_store.get_cached(run_id, cache_key, now=now)
            if cached is not None:
                result = dict(cached); result["cached"] = True; return result
        budget = self.result_store.reserve_budget(run_id, now=now)
        if not budget.get("allowed"):
            raise JudgeError(f"judge 预算耗尽: {budget.get('used')}/{self.max_calls_per_run}", code="judge_budget_exhausted")
        try:
            raw = self.provider.judge(packet)  # type: ignore[attr-defined]
        except Exception as exc:
            raise JudgeError(f"judge provider 失败: {type(exc).__name__}: {exc}", code="judge_provider_error") from exc
        findings, ranked, rejected = self._validate_findings(raw, valid_refs, seq_to_span)
        raw_map = raw if isinstance(raw, Mapping) else {}
        raw_constraints = raw_map.get("proposed_constraints")
        proposal_list = [item for item in raw_constraints if isinstance(item, Mapping)] if isinstance(raw_constraints, list) else []
        from .task_recovery import validate_judge_constraints
        constraint_validation = validate_judge_constraints(proposal_list, events)
        result = {
            "schema": "diagnosis-judge-v1", "run_id": run_id, "provider": self.provider_name,
            "prompt_version": self.PROMPT_VERSION, "source_digest": source_digest,
            "findings": findings, "ranked_root_causes": ranked, "rejected_findings": rejected,
            "proposed_constraints": constraint_validation["results"],
            "rejected_constraints": constraint_validation["rejected_constraints"],
            "cached": False, "generated_at": now,
            "provenance": {"authoritative": False, "derived": True, "lossy": True,
                           "synthesized": True, "provider": self.provider_name,
                           "prompt_version": self.PROMPT_VERSION, "source_digest": source_digest},
            "budget": {"used": int(str(budget.get("used") or 0)), "max": self.max_calls_per_run,
                       "remaining": int(str(budget.get("remaining") or 0))},
            "view": {"view_kind": "derived", "schema_version": "diagnosis-judge-v1",
                     "source": "diagnosis_judge", "canonical_source": "observability_events",
                     "derived": True, "lossy": True, "authoritative": False,
                     "truncated": False, "event_cursor": max(seq_to_span, default=0),
                     "event_count": len(events), "filters": {"run_id": run_id}},
        }
        self.result_store.put_cached(run_id, cache_key, result)
        return result


class StrictRubricJudgeProvider(RubricJudgeProvider):
    name = "rubric-strict-v1"
    def judge(self, packet: Mapping[str, object]) -> Mapping[str, object]:
        raw = super().judge(packet); result = dict(raw)
        raw_findings = raw.get("findings"); source = raw_findings if isinstance(raw_findings, list) else []
        result["findings"] = [item for item in source if isinstance(item, Mapping) and float(str(item.get("confidence", 0.5))) >= 0.75]
        return result
def run_parallel_judges(workspace_root: Path, providers: Sequence[object], run_id: str, events: Sequence[Mapping[str, object]], *,
                        diagnosis: Mapping[str, object] | None = None, timeout_seconds: float = 5.0, max_calls_per_run: int = 100) -> dict[str, object]:
    """Run multiple Judge providers concurrently and aggregate consensus."""
    from krelcode.state.session.checkpoint import aggregate_judge_reports
    services = [DiagnosisJudgeService(workspace_root, provider=provider, max_calls_per_run=max_calls_per_run) for provider in providers]
    class _Adapter:
        def __init__(self, service: DiagnosisJudgeService) -> None:
            self.service = service; self.name = service.provider_name
        def judge(self, _payload: Mapping[str, object]) -> Mapping[str, object]:
            return self.service.judge_run(run_id, events, diagnosis=diagnosis)
    parallel: Mapping[str, object] = run_providers_parallel([_Adapter(service) for service in services], {}, timeout_seconds=timeout_seconds, method="judge")
    raw_results = parallel.get("results")
    result_rows = [item for item in raw_results if isinstance(item, Mapping)] if isinstance(raw_results, list) else []
    reports = [dict(item["result"]) for item in result_rows if item.get("succeeded") and isinstance(item.get("result"), Mapping)]
    consensus: dict[str, object] = dict(aggregate_judge_reports(run_id, reports))
    consensus["parallel"] = {"provider_count": parallel.get("provider_count", 0), "succeeded": parallel.get("succeeded", 0),
        "failed": parallel.get("failed", 0), "timed_out": parallel.get("timed_out", 0), "degraded": parallel.get("degraded", False),
        "results": [{key: item.get(key) for key in ("provider", "succeeded", "timed_out", "error", "elapsed_ms")} for item in result_rows]}
    consensus["degraded"] = bool(parallel.get("degraded") or not reports); return consensus
