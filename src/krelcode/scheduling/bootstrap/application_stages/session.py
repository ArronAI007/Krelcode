"""Session-scoped checkpoints, usage, model switching, and telemetry."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, cast

from krelcode.decision.agent.usage import UsageTracker
from krelcode.contracts.cost_governance import CostDimensions
from krelcode.observability.cost_governance import LocalCostLedger
from krelcode.state.session.autocommit import AutoCommitter
from krelcode.state.session.checkpoint import CheckpointManager
from krelcode.state.session.controller import WorkspaceCheckpointRecorder
from krelcode.state.session.session_files import TimeTravelRecorder
from krelcode.state.session.commands.ports import ModelSwitchPort
from krelcode.decision.agent.turn.assemble.runtime_services import TelemetryServicePort
from krelcode.observability.telemetry import TelemetryRuntime, build_telemetry_runtime
from ..composition import build_model_switcher
from ..composition.event_delivery import (
    bind_subscriber,
    policies_for,
    require_ready,
)
from .context import ApplicationBuildContext
from .core import CoreServices


@dataclass(frozen=True)
class SessionServices:
    """Services owned by one process-level conversation session."""

    checkpoints: Optional[CheckpointManager]
    usage: UsageTracker
    model_switch: Optional[ModelSwitchPort]
    telemetry_runtime: TelemetryRuntime


async def build_session_services(
    context: ApplicationBuildContext,
    core: CoreServices,
) -> SessionServices:
    """Attach session resources after all runtime and extension ports exist."""
    loop = core.loop
    policies = policies_for(context.settings)
    # recorder 在会话启动时才挂载（session.setup_session），策略由装配根下发，
    # 避免 session 层自己去读配置（唯一所有者是 core.settings）。
    loop.session_recorder_policy = policies.critical("recorder")
    checkpoints: Optional[CheckpointManager] = None
    if not context.args.no_checkpoint:
        checkpoints = CheckpointManager(loop.tool_context.workspace_root)
        checkpoints.attach(loop.bus)

    def _time_travel_session_id() -> str:
        session_recorder = loop.services.session.recorder
        return session_recorder.path.stem if session_recorder is not None else ""

    time_travel = TimeTravelRecorder(
        loop.tool_context.workspace_root,
        lambda: loop.history,
        session_id_getter=_time_travel_session_id,
        redactor=core.redactor,
    )
    time_travel.attach(loop.bus)
    workspace_checkpoints = WorkspaceCheckpointRecorder(
        loop.tool_context.workspace_root,
        session_id_getter=_time_travel_session_id,
    )
    workspace_checkpoints.attach(loop.bus)

    usage = UsageTracker(model=getattr(loop.llm, "model", None))
    usage.attach(loop.bus)
    cost_ledger = getattr(core.runtime, "cost_ledger", None)
    if isinstance(cost_ledger, LocalCostLedger):
        def cost_dimensions() -> CostDimensions:
            return CostDimensions.from_attribution(
                loop.usage_attribution())

        usage.attach_cost_ledger(cost_ledger, cost_dimensions)
    model_switch = build_model_switcher(
        context.args,
        context.config,
        loop,
        usage,
        subagents=core.subagents,
        redactor=core.redactor,
        local_policy=context.local_policy,
    )

    if context.args.auto_commit:
        committer = AutoCommitter(loop.tool_context.workspace_root)
        if await committer.is_git_repo():
            await committer.ensure_local_exclude()
            bind_subscriber(
                loop.bus,
                committer.on_event,
                policies.advisory("auto_commit"),
                source="auto_commit",
            )
            context.note(
                "[git] 自动提交已开启（每轮有变更时 commit；"
                ".krelcode/ 已本地排除）")
        else:
            context.note("[git] 工作区不是 git 仓库，--auto-commit 未生效")

    telemetry_runtime = build_telemetry_runtime(
        context.config.get("telemetry"),
        provider=str(getattr(loop.llm, "name", "") or ""),
        model=str(getattr(loop.llm, "model", "") or ""),
        run_mode=context.run_mode.value,
        policy_allowed=context.local_policy.allow_telemetry,
    )
    # 只读运行时快照：/status、daemon status、doctor 共用同一份投影。
    # session/daemon 不能 import runtime，因此端口在这里（唯一装配点）注入。
    from krelcode.core.input_inbox import InputInbox  # noqa: PLC0415

    loop.services.session.input_inbox = InputInbox()
    loop.services.core.runtime_snapshot_port = _build_runtime_snapshot(
        context, core, loop, telemetry_runtime)
    loop.telemetry = cast(TelemetryServicePort, telemetry_runtime)
    telemetry_runtime.attach(loop.bus)
    # assembly 自检：本阶段应已挂上的关键订阅者（audit 由企业策略决定）。
    require_ready(
        loop.bus,
        required=(
            ("audit",) if bool(
                context.local_policy.audit
                and context.local_policy.audit.get("enabled", False)
            ) else ()
        ),
    )

    return SessionServices(
        checkpoints=checkpoints,
        usage=usage,
        model_switch=model_switch,
        telemetry_runtime=telemetry_runtime,
    )


def _build_runtime_snapshot(
    context: ApplicationBuildContext,
    core: CoreServices,
    loop: object,
    telemetry_runtime: TelemetryRuntime,
) -> object | None:
    """构造快照端口；缺 provider 的段会显式报 unavailable，而不是填 0。"""
    from krelcode.scheduling.runtime.execution.runtime_snapshot import TaskRuntimeSnapshot

    task_runtime = core.runtime.task_runtime
    if task_runtime is None:
        return None
    event_bus = core.loop.services.core.bus
    return TaskRuntimeSnapshot(
        task_runtime,
        durable=str(context.settings.runtime.durability_profile) != "ephemeral",
        delivery_health_provider=_delivery_health_provider(event_bus),
        stream_state_provider=_stream_state_provider(core.runtime),
        subagent_utilization_provider=_subagent_provider(core),
        limit_provider=_limit_provider(context),
        orchestration_snapshot_provider=_orchestration_snapshot_provider(core),
        environment_metrics_provider=_environment_metrics_provider(core),
        reconcile_metrics_provider=_reconcile_metrics_provider(task_runtime),
        schedule_metrics_provider=core.loop.services.core.schedule_metrics_provider,
        plan_control_provider=lambda: core.loop.tool_context.plan_control,
    )


def _orchestration_snapshot_provider(
    core: "CoreServices",
) -> Callable[[], Mapping[str, object] | None]:
    """编排 limiter 快照（等待数/观测告警）；未注入时返回 None。"""
    subagents = getattr(core, "subagents", None)
    if subagents is None:
        return lambda: None

    def _snapshot() -> Mapping[str, object] | None:
        limiter = getattr(subagents, "orchestration_limiter", None)
        take = getattr(limiter, "snapshot", None)
        if not callable(take):
            return None
        return dict(take().as_dict())

    return _snapshot


def _environment_metrics_provider(
    core: "CoreServices",
) -> Callable[[], Mapping[str, float] | None]:
    """环境池复用/预热指标（数值化）；缺环境池时返回 None。"""
    pool = getattr(core, "environment_pool", None)
    counts = getattr(pool, "capacity_counts", None)
    if not callable(counts):
        return lambda: None

    def _metrics() -> Mapping[str, float] | None:
        raw = counts()
        if not isinstance(raw, Mapping):
            return None
        result: dict[str, float] = {}
        for key, value in raw.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                result[str(key)] = float(value)
        return result

    return _metrics


def _reconcile_metrics_provider(
    task_runtime: object,
) -> Callable[[], Mapping[str, int] | None]:
    """副作用对账累计计数（本进程内）；属性缺失时返回 None。"""
    def _metrics() -> Mapping[str, int] | None:
        queries = getattr(task_runtime, "side_effect_reconcile_queries", None)
        if queries is None:
            return None
        return {
            "queries": int(queries),
            "failures": int(getattr(
                task_runtime, "side_effect_reconcile_failures", 0) or 0),
            "recovered": int(getattr(
                task_runtime, "side_effect_reconcile_recovered", 0) or 0),
        }

    return _metrics


def _limit_provider(context: ApplicationBuildContext) -> Callable[[], Tuple[Optional[int], str, str]]:
    """编排上限投影（total|None, source, basis）——与启动提示同一份解析。"""
    from krelcode.scheduling.subagent.limits import resolve_total

    resolution = resolve_total(
        context.settings.runtime.max_orchestration_concurrency,
        context.settings.runtime.max_concurrency,
    )
    resolved = (resolution.total, resolution.source.value, resolution.basis)
    return lambda: resolved


def _stream_state_provider(
    runtime: AgentRuntime,
) -> Callable[[], Mapping[str, object]]:
    """当前查询事件流的降级状态（F2 诊断用）；没有查询时保持 unattached。"""

    def _state() -> Mapping[str, object]:
        engine = runtime.query_engine
        degradation = engine.degradation
        return {
            "mode": str(degradation.mode),
            "dropped_count": int(degradation.dropped_count),
            "cursor": int(degradation.cursor),
        }

    return _state


def _subagent_provider(
    core: "CoreServices",
) -> Callable[[], Tuple[int, int | None]] | None:
    """子代理占用：优先 limiter 快照，其次按活动 id 计数。"""
    subagents = getattr(core, "subagents", None)
    if subagents is None:
        return None

    def _usage() -> tuple[int, int | None]:
        limiter = subagents.orchestration_limiter
        if limiter is not None:
            snapshot = limiter.snapshot()
            return int(snapshot.active_subagents), int(snapshot.total)
        return len(subagents.active_ids()), None

    return _usage


from typing import Callable, Mapping, Optional, Sequence, Tuple  # noqa: E402

from krelcode.decision.agent.turn.entry.runtime import AgentRuntime  # noqa: E402
from krelcode.core.events import EventBus  # noqa: E402


def _delivery_health_provider(
    event_bus: "EventBus",
) -> Callable[[], Sequence[Tuple[str, int, str, int | None]]]:
    """把 EventBus 的 DeliveryHealth 投影成快照需要的最小行。"""

    def _rows() -> Tuple[Tuple[str, int, str, int | None], ...]:
        health = event_bus.delivery_health
        rows = []
        for item in health():
            rows.append((
                str(getattr(item, "subscriber", "")),
                int(getattr(item, "failure_count", 0) or 0),
                str(getattr(item, "last_failure_kind", "") or ""),
                None,
            ))
        return tuple(rows)

    return _rows


__all__ = ["SessionServices", "build_session_services"]
