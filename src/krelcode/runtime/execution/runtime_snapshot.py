"""运行时快照的只读聚合器。

为什么在 ``runtime``：它要读 ``LocalTaskRuntime`` 的内存计数（队列、租约、公平性、
待对账）。``session`` / ``daemon`` / ``entrypoints`` 不能 import 本模块（依赖白名单），
它们只认识 ``contracts.runtime_snapshot.RuntimeSnapshotPort``，由 ``bootstrap`` 注入。

只读约束：本模块**不写状态文件、不发事件、不推进 sequence**。需要"此刻"时由调用方
注入时钟，聚合器本身只做投影。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, Tuple

from krelcode.contracts.concurrency import FairnessMetrics
from krelcode.contracts.orchestration_limit import LimitSource, OrchestrationLimitView
from .capacity_counts import count_states
from krelcode.contracts.runtime_snapshot import (
    SCHEMA_VERSION,
    CapacitySection,
    DeliverySection,
    FairnessSection,
    LeaseSection,
    OrchestrationSection,
    PendingReconcile,
    PlanNodeSection,
    PlanSection,
    ReconcileSection,
    RuntimeSnapshot,
    ScheduleSection,
    SnapshotSource,
    StreamSection,
    SubagentSection,
    SubscriberHealth,
    TaskSection,
    TenantQueue,
)

__all__ = ["TaskRuntimeSnapshot", "persisted_snapshot"]

#: 订阅者健康投影：``(name, failure_count, last_failure_kind, last_failure_age_ms)``。
DeliveryHealthRow = Tuple[str, int, str, int | None]
DeliveryHealthProvider = Callable[[], Sequence[DeliveryHealthRow]]
#: 编排上限投影：``(total|None, source, basis)``。由装配根提供（subagent 包持有配置）。
LimitProvider = Callable[[], Tuple[Optional[int], str, str]]
StreamStateProvider = Callable[[], Mapping[str, object] | None]
SubagentUtilizationProvider = Callable[[], Tuple[int, int | None]]


class TaskRuntimeSnapshot:
    """把 ``LocalTaskRuntime`` 的只读面拼成一个快照。"""

    def __init__(
        self,
        runtime: Any,
        *,
        clock: Callable[[], float] = time.time,
        durable: bool = True,
        delivery_health_provider: DeliveryHealthProvider | None = None,
        stream_state_provider: StreamStateProvider | None = None,
        subagent_utilization_provider: SubagentUtilizationProvider | None = None,
        limit_provider: "LimitProvider | None" = None,
        orchestration_snapshot_provider: (
            Callable[[], Mapping[str, object] | None] | None
        ) = None,
        environment_metrics_provider: (
            Callable[[], Mapping[str, float] | None] | None
        ) = None,
        reconcile_metrics_provider: (
            Callable[[], Mapping[str, int] | None] | None
        ) = None,
        schedule_metrics_provider: (
            Callable[[], Mapping[str, object] | None] | None
        ) = None,
        plan_control_provider: Callable[[], object | None] | None = None,
    ) -> None:
        self.runtime = runtime
        self._clock = clock
        self._durable = bool(durable)
        self._delivery = delivery_health_provider
        self._stream = stream_state_provider
        self._subagents = subagent_utilization_provider
        self._limit = limit_provider
        self._orchestration = orchestration_snapshot_provider
        self._environment = environment_metrics_provider
        self._reconcile = reconcile_metrics_provider
        self._schedules = schedule_metrics_provider
        self._plan = plan_control_provider

    # -- 端口 --------------------------------------------------------------
    def snapshot(self) -> RuntimeSnapshot:
        now = float(self._clock())
        tasks, leases, fairness, capacity = self._task_sections()
        return RuntimeSnapshot(
            schema_version=SCHEMA_VERSION,
            source=SnapshotSource.LIVE,
            generated_at=now,
            durable=self._durable,
            tasks=tasks,
            leases=leases,
            fairness=fairness,
            subagents=self._subagent_section(),
            delivery=self._delivery_section(now),
            stream=self._stream_section(),
            capacity=capacity,
            reconcile=self._reconcile_section(now),
            orchestration=self._orchestration_section(),
            schedules=self._schedule_section(),
            plan=self._plan_section(),
        )

    # -- 段 ----------------------------------------------------------------
    def _task_sections(
        self,
    ) -> tuple[TaskSection, LeaseSection, FairnessSection, CapacitySection]:
        states = tuple(self.runtime.list_tasks())
        by_status: dict[str, int] = {}
        for state in states:
            key = str(getattr(state.status, "value", state.status))
            by_status[key] = by_status.get(key, 0) + 1
        active = sum(
            count for key, count in by_status.items()
            if key in {"running", "retrying"}
        )
        queued = by_status.get("queued", 0)

        metrics = self.runtime.capacity_snapshot()
        oldest_wait = getattr(metrics, "oldest_queue_wait_ms", None)
        admissions = getattr(
            getattr(self.runtime, "capacity", None), "limits", None)
        admission_limit = int(
            getattr(admissions, "max_active_tasks", 0) or 0)
        capacity_metrics: dict[str, float] = {}
        raw_metrics = getattr(metrics, "metrics", None)
        if isinstance(raw_metrics, Mapping):
            for key, value in raw_metrics.items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    capacity_metrics[str(key)] = float(value)
        env_provider = self._environment
        if env_provider is not None:
            try:
                env_values = env_provider()
            except Exception:
                capacity_metrics["environment_metrics_error"] = 1.0
                env_values = None
            if isinstance(env_values, Mapping):
                for key, value in env_values.items():
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        capacity_metrics[str(key)] = float(value)
        capacity = CapacitySection(
            storage_pressure=float(
                getattr(self.runtime.capacity, "storage_pressure", 0.0) or 0.0),
            draining=isinstance(
                getattr(metrics, "drain_state", "serving"), str)
            and str(getattr(metrics, "drain_state", "serving")) != "serving",
            admission_limit=admission_limit,
            metrics=capacity_metrics,
        )

        concurrency = self.runtime.concurrency_snapshot()
        lease_states = [
            state for state in states
            if getattr(state, "lease", None) is not None
            and not bool(getattr(state.status, "terminal", False))
        ]
        oldest_lease: int | None = None
        now = float(self._clock())
        for state in lease_states:
            started = float(getattr(state, "updated_at", 0.0) or 0.0)
            if started <= 0:
                continue
            age_ms = max(0, int((now - started) * 1000))
            if oldest_lease is None or age_ms > oldest_lease:
                oldest_lease = age_ms
        # 只统计"当前活动"的 fence token：终态任务保留 token 是为了审计，
        # 计入 active 会让运维误以为有并发写者。
        fencing = sum(
            1 for state in states
            if str(getattr(state, "fence_token", "") or "")
            and not bool(getattr(state.status, "terminal", False)))

        leases = LeaseSection(
            active=int(getattr(concurrency, "runtime_active_leases", 0) or 0),
            oldest_lease_age_ms=oldest_lease,
            fencing_tokens=fencing,
        )
        pending_ids = tuple(
            str(getattr(state, "task_id", "")) for state in states
            if str(getattr(state, "parent_task_id", "") or "")
            and not bool(getattr(state.status, "terminal", False))
        )
        retries = sum(
            max(0, int(getattr(state, "attempts", 1) or 1) - 1)
            for state in states)
        effects_pending = 0
        effects_unknown = 0
        for state in states:
            for effect in getattr(state, "side_effects", ()) or ():
                status_value = getattr(effect, "status", "")
                raw = str(
                    getattr(status_value, "value", status_value) or ""
                ).lower()
                if raw == "pending":
                    effects_pending += 1
                elif raw == "unknown":
                    effects_unknown += 1
        tasks = TaskSection(
            active=active,
            queued=queued,
            oldest_queue_wait_ms=(
                None if oldest_wait is None else int(oldest_wait)),
            by_status=by_status,
            children_pending=len(pending_ids),
            children_pending_ids=pending_ids,
            retries=retries,
            side_effects_pending=effects_pending,
            side_effects_unknown=effects_unknown,
        )
        fairness = FairnessSection(
            tenants=self._tenant_queues(
                tuple(getattr(concurrency, "fairness", ()) or ())),
            priority_aging_seconds=self._aging_seconds(),
            background_reserved_slots=self._background_slots(),
        )
        return tasks, leases, fairness, capacity

    def _tenant_queues(
        self, fairness: Sequence[FairnessMetrics],
    ) -> Tuple[TenantQueue, ...]:
        now = float(self._clock())
        queues: list[TenantQueue] = []
        for item in fairness:
            queues.append(TenantQueue(
                tenant_id=str(item.tenant_id),
                queued=int(item.queued_tasks),
                active=int(item.active_slots),
                last_served_age_ms=None,
            ))
        del now  # 时间留给未来扩展（last_served 目前不提供），保持接口稳定
        return tuple(queues)

    def _aging_seconds(self) -> float:
        scheduler = getattr(self.runtime, "_fair_scheduler", None)
        return float(getattr(scheduler, "priority_aging_interval_seconds", 0.0))

    def _background_slots(self) -> int:
        scheduler = getattr(self.runtime, "_fair_scheduler", None)
        return int(getattr(scheduler, "background_reserved_slots", 0))

    def limit_view(self) -> OrchestrationLimitView:
        """编排上限的可读投影（任务 + 子代理共享一条上限）。"""
        states = tuple(self.runtime.list_tasks())
        specs = getattr(self.runtime, "_task_specs", {})
        counts = count_states(states, specs)
        queued = counts.queued
        subagents = counts.active_subagents
        tasks = counts.active_user_tasks
        provider = self._limit
        if provider is None:
            scheduler = getattr(self.runtime, "_fair_scheduler", None)
            return OrchestrationLimitView(
                total=None, active_tasks=tasks, active_subagents=subagents,
                queued=queued, source=LimitSource.DISABLED,
                default_basis="未注入上限投影",
                effective_total=getattr(
                    scheduler, "effective_max_active", None),
            )
        total, source, basis = provider()
        scheduler = getattr(self.runtime, "_fair_scheduler", None)
        effective = getattr(scheduler, "effective_max_active", None)
        return OrchestrationLimitView(
            total=total, active_tasks=tasks, active_subagents=subagents,
            queued=queued, source=source, default_basis=basis,
            effective_total=effective,
        )

    def _orchestration_section(self) -> OrchestrationSection:
        """编排上限 + 等待/观测告警（limiter 快照可选；缺失时显式留空）。"""
        try:
            view = self.limit_view()
        except Exception as exc:  # 观测失败可见：带回 observation_error，不伪造上限
            states = tuple(self.runtime.list_tasks())
            active = sum(
                1 for state in states
                if str(getattr(state.status, "value", state.status))
                in {"running", "retrying"}
            )
            queued = sum(
                1 for state in states
                if str(getattr(state.status, "value", state.status)) == "queued"
            )
            return OrchestrationSection(
                total=None,
                active_tasks=active,
                queued=queued,
                source="unavailable",
                observation_error=f"{type(exc).__name__}: {exc}",
            )
        waiting = 0
        observation_error = ""
        provider = self._orchestration
        if provider is not None:
            try:
                data = provider()
            except Exception as exc:  # 观测失败可见，不静默当 0
                data = None
                observation_error = f"{type(exc).__name__}: {exc}"
            if isinstance(data, Mapping):
                waiting = _as_int(data.get("waiting"))
                observation_error = str(
                    data.get("observation_error") or observation_error)
        return OrchestrationSection(
            total=view.total,
            active_tasks=view.active_tasks,
            active_subagents=view.active_subagents,
            queued=view.queued,
            waiting=waiting,
            saturated=view.saturated,
            source=LimitSource(view.source).value,
            default_basis=view.default_basis,
            effective_total=view.effective_total,
            observation_error=observation_error,
        )

    def _subagent_section(self) -> SubagentSection:
        provider = self._subagents
        if provider is None:
            # 子代理不在 task runtime 内，没有 provider 时只能报不可用，
            # 绝不能并入 tasks.active（见 data-model 不变量 §3.1）。
            return SubagentSection(active=0, slots_total=None, source="unavailable")
        active, total = provider()
        return SubagentSection(
            active=int(active),
            slots_total=None if total is None else int(total),
            source="limiter",
        )

    def _schedule_section(self) -> ScheduleSection | None:
        provider = self._schedules
        if provider is None:
            return None
        try:
            values = provider()
        except Exception as exc:  # 观测失败可见
            return ScheduleSection(source=f"error:{type(exc).__name__}")
        if not isinstance(values, Mapping):
            return None
        return ScheduleSection(
            definitions=_as_int(values.get("definitions")),
            enabled=_as_int(values.get("enabled")),
            pending_occurrences=_as_int(values.get("pending_occurrences")),
            running=bool(values.get("running", False)),
            source=str(values.get("source") or "live"),
        )

    def _plan_section(self) -> PlanSection | None:
        provider = self._plan
        if provider is None:
            return None
        try:
            control = provider()
        except Exception as exc:
            return PlanSection(source=f"error:{type(exc).__name__}")
        if control is None:
            return None
        raw = getattr(control, "as_dict", None)
        data: Mapping[str, object] | None
        if callable(raw):
            converted = raw()
            data = converted if isinstance(converted, Mapping) else None
        elif isinstance(control, Mapping):
            data = control
        else:
            data = None
        if data is None:
            return None
        raw_nodes = data.get("nodes")
        nodes: list[PlanNodeSection] = []
        if isinstance(raw_nodes, (list, tuple)):
            for item in raw_nodes:
                if not isinstance(item, Mapping):
                    continue
                deps = item.get("depends_on")
                nodes.append(PlanNodeSection(
                    id=str(item.get("id") or ""),
                    status=str(
                        getattr(item.get("status"), "value", item.get("status"))
                        or ""),
                    owner=str(item.get("owner") or ""),
                    parallel_group=str(item.get("parallel_group") or ""),
                    runtime_task_id=str(item.get("runtime_task_id") or ""),
                    depends_on=tuple(
                        str(dep) for dep in deps
                    ) if isinstance(deps, (list, tuple)) else (),
                ))
        if not nodes:
            return None
        revision_raw = data.get("revision")
        revision_id = str(data.get("revision_id") or "")
        if not revision_id and isinstance(revision_raw, Mapping):
            revision_id = str(revision_raw.get("revision_id") or "")
        return PlanSection(
            mode=str(
                getattr(data.get("mode"), "value", data.get("mode")) or "todo"),
            revision_id=revision_id,
            approval=str(
                getattr(data.get("approval"), "value", data.get("approval"))
                or "none"),
            nodes=tuple(nodes),
        )

    def _delivery_section(self, now: float) -> DeliverySection:
        provider = self._delivery
        if provider is None:
            return DeliverySection(subscribers=(), total_failures=0)
        rows = []
        total = 0
        for name, count, kind, age_ms in provider():
            total += int(count)
            rows.append(SubscriberHealth(
                name=str(name),
                failure_count=int(count),
                last_failure_kind=str(kind),
                last_failure_age_ms=None if age_ms is None else int(age_ms),
            ))
        return DeliverySection(
            subscribers=tuple(rows), total_failures=int(total))

    def _stream_section(self) -> StreamSection:
        provider = self._stream
        if provider is None:
            return StreamSection(mode="unavailable")
        state = provider()
        if not isinstance(state, Mapping):
            return StreamSection(mode="unavailable")
        return StreamSection(
            mode=str(state.get("mode", "unavailable")),
            dropped_count=_as_int(state.get("dropped_count")),
            cursor=_as_int(state.get("cursor")),
        )

    def _reconcile_section(self, now: float) -> ReconcileSection:
        pending_ids = tuple(self.runtime.pending_reconcile_tasks())
        rows: list[PendingReconcile] = []
        for task_id in pending_ids:
            residual = ""
            since_ms: int | None = None
            try:
                state = self.runtime.inspect(task_id)
            except KeyError:
                state = None
            if state is not None:
                details = getattr(getattr(state, "error_info", None), "details", None)
                if isinstance(details, Mapping):
                    residual = str(details.get("residual_state", "") or "")
                updated = float(getattr(state, "updated_at", 0.0) or 0.0)
                if updated > 0:
                    since_ms = max(0, int((now - updated) * 1000))
            rows.append(PendingReconcile(
                task_id=str(task_id),
                residual_state=residual,
                since_ms=since_ms,
            ))
        queries = failures = recovered = 0
        reconcile_provider = self._reconcile
        if reconcile_provider is not None:
            try:
                values = reconcile_provider()
            except Exception:
                values = None
            if isinstance(values, Mapping):
                queries = _as_int(values.get("queries"))
                failures = _as_int(values.get("failures"))
                recovered = _as_int(values.get("recovered"))
        return ReconcileSection(
            pending=tuple(rows),
            pending_count=len(rows),
            queries=queries,
            failures=failures,
            recovered=recovered,
        )


def persisted_snapshot(
    state_path: Path,
    *,
    clock: Callable[[], float] = time.time,
) -> RuntimeSnapshot:
    """只读持久化视图（给 ``doctor --runtime``）。

    支持两种落盘布局：分区目录（``*/state.json``，生产默认）与单文件
    ``tasks.json``。没有 live runtime 时，内存段（租约/公平性/投递/健康/子代理）
    一律 ``None`` 并写原因——**不伪造 0**。
    """
    by_status: dict[str, int] = {}
    pending: list[PendingReconcile] = []
    now = float(clock())
    for record in _iter_persisted_states(Path(state_path)):
        status = str(record.get("status", "") or "")
        if status:
            by_status[status] = by_status.get(status, 0) + 1
        details = record.get("error_info")
        details = details.get("details") if isinstance(details, Mapping) else None
        if (
            status == "cancelling"
            and isinstance(details, Mapping)
            and details.get("pending_reconcile")
        ):
            updated = _as_float(record.get("updated_at"))
            pending.append(PendingReconcile(
                task_id=str(record.get("task_id", "")),
                residual_state=str(details.get("residual_state", "") or ""),
                since_ms=(
                    max(0, int((now - updated) * 1000)) if updated > 0 else None),
            ))
    active = sum(
        count for key, count in by_status.items()
        if key in {"running", "retrying"}
    )
    return RuntimeSnapshot(
        schema_version=SCHEMA_VERSION,
        source=SnapshotSource.PERSISTED,
        generated_at=now,
        durable=True,
        tasks=TaskSection(
            active=active,
            queued=by_status.get("queued", 0),
            oldest_queue_wait_ms=None,
            by_status=by_status,
        ),
        reconcile=ReconcileSection(
            pending=tuple(pending), pending_count=len(pending)),
        unavailable_reason=(
            "runtime 未运行：租约/公平性/投递健康/事件流降级/子代理槽只在 live "
            "运行时可得"),
    )


def _iter_persisted_states(state_path: Path) -> Tuple[Mapping[str, object], ...]:
    """读两种布局的持久任务状态；损坏的记录跳过（doctor 另有完整性检查）。"""
    records: list[Mapping[str, object]] = []
    if state_path.is_dir():
        for path in sorted(state_path.glob("*/state.json")):
            if path.is_symlink():
                continue
            record = _read_state(path)
            if record is not None:
                records.append(record)
        return tuple(records)
    raw = _read_state(state_path) if state_path.is_file() else None
    if raw is None:
        return ()
    tasks = raw.get("tasks")
    if not isinstance(tasks, Mapping):
        return ()
    for value in tasks.values():
        if not isinstance(value, Mapping):
            continue
        state = value.get("state", value)
        if isinstance(state, Mapping):
            records.append(state)
    return tuple(records)


def _as_float(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return 0.0
    try:
        return float(value)
    except ValueError:
        return 0.0


def _as_int(value: object) -> int:
    if isinstance(value, bool):
        return int(value)
    if not isinstance(value, (int, float, str)):
        return 0
    try:
        return int(value)
    except ValueError:
        return 0


def _read_state(path: Path) -> Mapping[str, object] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, Mapping) else None
