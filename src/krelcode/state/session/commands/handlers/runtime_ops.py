"""``/status`` 与运行时诊断命令的处理器。

只消费 ``contracts`` 契约：本模块不 import ``runtime``（依赖白名单不允许），
具体聚合器由 ``bootstrap`` 注入。序列化一律走 ``as_dict()``，避免三个入口各写一份
字段映射。
"""

from __future__ import annotations

import contextvars
import json
from typing import Mapping

from ...commands.context import CommandContext
from ...commands.types import CommandResult
from krelcode.contracts.runtime_snapshot import RuntimeSnapshot, SnapshotSource

__all__ = ["handle_status", "render_runtime_snapshot"]

#: 渲染函数保持纯函数签名；端口经 contextvar 传入（同一次命令调用内有效）。
_ACTIVE_PORT: "contextvars.ContextVar[object | None]" = contextvars.ContextVar(
    "krelcode_status_port", default=None)


async def handle_status(ctx: CommandContext) -> CommandResult:
    """``/status [--json]``：一条命令看清运行时。"""
    token = _ACTIVE_PORT.set(ctx.runtime_snapshot)
    try:
        return _render_snapshot(ctx)
    finally:
        _ACTIVE_PORT.reset(token)


def _render_snapshot(ctx: CommandContext) -> CommandResult:
    snapshot = _take_snapshot(ctx.runtime_snapshot)
    if snapshot is None:
        return CommandResult(
            handled=True, output=("  （运行时快照不可用）",))
    if "--json" in ctx.request.arguments:
        return CommandResult(
            handled=True,
            output=(json.dumps(snapshot.as_dict(), ensure_ascii=False),),
        )
    return CommandResult(
        handled=True, output=render_runtime_snapshot(snapshot))


def _take_snapshot(port: object) -> RuntimeSnapshot | None:
    take = getattr(port, "snapshot", None)
    if not callable(take):
        return None
    snapshot = take()
    return snapshot if isinstance(snapshot, RuntimeSnapshot) else None


def render_runtime_snapshot(snapshot: RuntimeSnapshot) -> tuple[str, ...]:
    """文本摘要：七段关键值；不可用的段显式说明原因。"""
    lines = [
        f"  source: {SnapshotSource(snapshot.source).value}"
        f" · durable: {'yes' if snapshot.durable else 'no'}",
    ]
    if snapshot.source is not SnapshotSource.LIVE and snapshot.unavailable_reason:
        lines.append(f"  注意: {snapshot.unavailable_reason}")
    tasks = snapshot.tasks
    if tasks is not None:
        lines.append(
            f"  任务: 活动 {tasks.active} · 排队 {tasks.queued}"
            + (
                f" · 最老排队 {tasks.oldest_queue_wait_ms}ms"
                if tasks.oldest_queue_wait_ms is not None else ""
            )
            + _by_status(tasks.by_status)
        )
    if tasks is not None:
        # interrupted = 可恢复任务（不是终态）；只在括号里看一眼很容易漏。
        recoverable = int(tasks.by_status.get("interrupted", 0))
        if recoverable:
            lines.append(
                f"  待恢复: {recoverable} 个（interrupted；启动时 recover 或 /resume）")
        if tasks.children_pending:
            ids = "、".join(tasks.children_pending_ids[:5])
            lines.append(
                f"  未回收子代理: {tasks.children_pending} 个（{ids}）")
    leases = snapshot.leases
    if leases is not None:
        lines.append(
            f"  租约: 活动 {leases.active}"
            + (
                f" · 最老 {leases.oldest_lease_age_ms}ms"
                if leases.oldest_lease_age_ms is not None else ""
            )
            + f" · fence {leases.fencing_tokens}"
        )
    fairness = snapshot.fairness
    if fairness is not None:
        lines.append(
            f"  公平性: {len(fairness.tenants)} 个租户"
            f" · 老化 {fairness.priority_aging_seconds:g}s"
            f" · background 预留 {fairness.background_reserved_slots}"
        )
    limit = _snapshot_orchestration(snapshot) or _limit_view()
    if limit is not None:
        if limit["total"] is None:
            effective = limit.get("effective_total")
            total = (
                f"不设总上限（按类合计 {effective}）"
                if effective is not None else "不设总上限")
        else:
            total = str(limit["total"])
        waiting = _int_value(limit.get("waiting"))
        lines.append(
            f"  编排上限: {total}（{limit['source']}"
            + (f"，{limit['default_basis']}" if limit.get("default_basis") else "")
            + f"）· 任务 {limit['active_tasks']} · 子代理 {limit['active_subagents']}"
            f" · 排队 {limit['queued']}"
            + (f" · 等待 {waiting}" if waiting else "")
            + (" · 已达上限" if bool(limit.get("saturated", False)) else "")
        )
        error = str(limit.get("observation_error", "") or "")
        if error:
            lines.append(f"  编排告警: 任务占用观测失败（{error}）")
    subagents = snapshot.subagents
    if subagents is not None:
        if subagents.slots_total is None:
            slots = "未设上限" if subagents.source == "limiter" else "不可用"
        elif subagents.slots_total == 0:
            slots = "未设上限"
        else:
            slots = str(subagents.slots_total)
        lines.append(
            f"  子代理: 活动 {subagents.active} · 槽 {slots}"
            f"（source={subagents.source}）"
        )
    delivery = snapshot.delivery
    if delivery is not None:
        lines.append(
            f"  事件投递: {len(delivery.subscribers)} 个订阅者"
            f" · 失败累计 {delivery.total_failures}")
        for subscriber in delivery.subscribers:
            if subscriber.failure_count <= 0:
                continue
            lines.append(
                f"    - {subscriber.name}: {subscriber.failure_count} 次"
                f"（最近 {subscriber.last_failure_kind or '未知'}）"
            )
    stream = snapshot.stream
    if stream is not None:
        lines.append(
            f"  事件流: {stream.mode}"
            f" · 丢弃 {stream.dropped_count} · cursor {stream.cursor}")
    capacity = snapshot.capacity
    if capacity is not None:
        lines.append(
            f"  容量: 存储压力 {capacity.storage_pressure:.2f}"
            f" · 准入上限 {capacity.admission_limit}"
            f" · {'draining' if capacity.draining else 'serving'}"
        )
        metrics = capacity.metrics
        if metrics:
            parts = []
            for key in (
                "warm_hit_rate",
                "reuse_hits",
                "reuse_attempts",
                "ready",
                "warm",
                "idle",
                "leased",
                "environment_ready_ratio",
                "environment_metrics_error",
            ):
                if key in metrics:
                    value = metrics[key]
                    parts.append(
                        f"{key}={value:g}" if isinstance(value, float)
                        else f"{key}={value}"
                    )
            if parts:
                lines.append("  环境/容量指标: " + " · ".join(parts))
    plan = getattr(snapshot, "plan", None)
    if plan is not None:
        counts: dict[str, int] = {}
        for node in plan.nodes:
            counts[node.status] = counts.get(node.status, 0) + 1
        summary = " ".join(
            f"{key}={value}" for key, value in sorted(counts.items()))
        lines.append(
            f"  计划: mode={plan.mode} · rev={plan.revision_id[:12]}"
            f" · approval={plan.approval} · 节点 {len(plan.nodes)}"
            + (f"（{summary}）" if summary else "")
        )
        for node in plan.nodes[:8]:
            task = f" · task={node.runtime_task_id}" if node.runtime_task_id else ""
            print_parallel = (
                f" · parallel={node.parallel_group}"
                if node.parallel_group else "")
            lines.append(
                f"    - {node.id} [{node.owner or '-'}] {node.status}"
                f"{print_parallel}{task}")
    schedules = getattr(snapshot, "schedules", None)
    if schedules is not None:
        lines.append(
            f"  周期调度: 定义 {schedules.definitions}"
            f" · 启用 {schedules.enabled}"
            f" · 待触发 {schedules.pending_occurrences}"
            f" · {'running' if schedules.running else 'stopped'}"
        )
    reconcile = snapshot.reconcile
    if reconcile is not None:
        counters = ""
        if reconcile.queries or reconcile.failures or reconcile.recovered:
            counters = (
                f" · 查询 {reconcile.queries} · 失败 {reconcile.failures}"
                f" · 已确认 {reconcile.recovered}")
        lines.append(
            f"  待对账: {reconcile.pending_count} 个{counters}")
        for item in reconcile.pending:
            since = f"{item.since_ms}ms" if item.since_ms is not None else "-"
            lines.append(
                f"    - {item.task_id}: 残留 {item.residual_state or '-'}"
                f" · 已等待 {since}")
    return tuple(lines)


def _snapshot_orchestration(
    snapshot: object,
) -> Mapping[str, object] | None:
    """优先用契约内的 orchestration 段；旧快照对象没有该字段时回退 contextvar。"""
    section = getattr(snapshot, "orchestration", None)
    if section is None:
        return None
    raw = getattr(section, "as_dict", None)
    if callable(raw):
        data = raw()
        return data if isinstance(data, Mapping) else None
    return {
        "total": getattr(section, "total", None),
        "active_tasks": getattr(section, "active_tasks", 0),
        "active_subagents": getattr(section, "active_subagents", 0),
        "queued": getattr(section, "queued", 0),
        "waiting": getattr(section, "waiting", 0),
        "saturated": getattr(section, "saturated", False),
        "source": getattr(section, "source", ""),
        "default_basis": getattr(section, "default_basis", ""),
        "effective_total": getattr(section, "effective_total", None),
        "observation_error": getattr(section, "observation_error", ""),
    }


def _limit_view() -> Mapping[str, object] | None:
    """当前命令上下文里若有编排上限投影就取出来（没有就跳过这一行）。"""
    port = _ACTIVE_PORT.get()
    take = getattr(port, "limit_view", None)
    if not callable(take):
        return None
    view = take()
    as_dict = getattr(view, "as_dict", None)
    return as_dict() if callable(as_dict) else None


def _int_value(value: object) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0


def _by_status(by_status: Mapping[str, int]) -> str:
    if not by_status:
        return ""
    pairs = " ".join(
        f"{key}={value}" for key, value in sorted(by_status.items()))
    return f"（{pairs}）"


def _unavailable(message: str) -> CommandResult:
    return CommandResult(handled=True, output=(message,))
